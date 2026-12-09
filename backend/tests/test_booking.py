"""
Unit & integration tests for backend/booking.py (Google Calendar & Meet booking engine).
Uses a deterministic in-memory FakeGoogleCalendarClient so tests never hit live Google APIs.
"""

import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from booking import (
    DEFAULT_BOOKING_CONFIG,
    _parse_iso_utc,
    _subtract_interval,
    compute_available_days,
    create_booking_router,
    load_booking_config,
)


class FakeGoogleCalendarClient:
    def __init__(self, initial_busy: Optional[List[Tuple[datetime, datetime]]] = None):
        self.configured = True
        self.busy: List[Tuple[datetime, datetime]] = list(initial_busy or [])
        self.events: Dict[str, Dict] = {}
        self.counter = 0

    def is_configured(self) -> bool:
        return self.configured

    def invalidate_cache(self) -> None:
        pass

    async def query_freebusy(
        self,
        time_min_utc: datetime,
        time_max_utc: datetime,
        calendar_ids: List[str],
        *,
        use_cache: bool = True,
    ) -> List[Tuple[datetime, datetime]]:
        # Combine static external busy blocks with created events (simulating live Google Calendar)
        out = list(self.busy)
        for ev in self.events.values():
            out.append((_parse_iso_utc(ev["start_iso"]), _parse_iso_utc(ev["end_iso"])))
        return out

    async def create_event(self, **kwargs) -> Tuple[str, str]:
        self.counter += 1
        eid = f"fake-ev-{self.counter}"
        meet = f"https://meet.google.com/abc-defg-hi{self.counter}"
        self.events[eid] = {**kwargs, "id": eid, "meet_url": meet}
        return eid, meet

    async def patch_event(self, **kwargs) -> str:
        eid = kwargs["event_id"]
        assert eid in self.events
        self.events[eid]["start_iso"] = kwargs["start_iso"]
        self.events[eid]["end_iso"] = kwargs["end_iso"]
        self.events[eid]["description"] = kwargs["description"]
        return self.events[eid]["meet_url"]

    async def delete_event(self, **kwargs) -> None:
        eid = kwargs["event_id"]
        self.events.pop(eid, None)


def test_compute_available_days_tue_thu_windows_and_15m_buffer():
    # Monday Dec 7, 2026 15:00 UTC (9:00 AM CST)
    now_utc = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    # Busy on Tuesday Dec 8, 1:30 PM - 2:00 PM CST (19:30 - 20:00 UTC)
    busy = [
        (
            datetime(2026, 12, 8, 19, 30, tzinfo=timezone.utc),
            datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc),
        )
    ]
    days = compute_available_days(
        now_utc=now_utc,
        busy_intervals=busy,
        confirmed_dates_count={},
        cfg=DEFAULT_BOOKING_CONFIG,
    )
    assert len(days) == 4  # Tue Dec 8, Thu Dec 10, Tue Dec 15, Thu Dec 17
    assert [d["date"] for d in days] == [
        "2026-12-08",
        "2026-12-10",
        "2026-12-15",
        "2026-12-17",
    ]
    # On Dec 8, 1:30-2:00 PM busy padded ±15m => [1:15 PM, 2:15 PM] CST => blocks 1:00, 1:30, 2:00 PM
    tue_starts = [s["start"] for s in days[0]["slots"]]
    assert tue_starts == [
        "2026-12-08T20:30:00Z",  # 2:30 PM CST
        "2026-12-08T21:00:00Z",  # 3:00 PM CST
        "2026-12-08T21:30:00Z",  # 3:30 PM CST
        "2026-12-08T22:00:00Z",  # 4:00 PM CST
    ]
    # On Dec 10 (fully free), all 7 slots 1:00 PM - 4:00 PM CST should be open
    assert len(days[1]["slots"]) == 7


def test_compute_available_days_exact_15m_buffer_boundary_allowed():
    now_utc = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    # Busy ends at 1:15 PM CST (19:15 UTC) => 1:30 PM CST (19:30 UTC) has exact 15m buffer -> ALLOWED
    busy = [
        (
            datetime(2026, 12, 8, 18, 30, tzinfo=timezone.utc),
            datetime(2026, 12, 8, 19, 15, tzinfo=timezone.utc),
        )
    ]
    days = compute_available_days(
        now_utc=now_utc,
        busy_intervals=busy,
        confirmed_dates_count={},
        cfg=DEFAULT_BOOKING_CONFIG,
    )
    tue_starts = [s["start"] for s in days[0]["slots"]]
    assert "2026-12-08T19:00:00Z" not in tue_starts  # 1:00 PM overlaps
    assert "2026-12-08T19:30:00Z" in tue_starts      # 1:30 PM has exact 15m gap


def test_compute_available_days_12h_notice_and_daily_cap():
    # Tuesday Dec 8 at 08:00 UTC (2:00 AM CST): +12h => 2:00 PM CST (20:00 UTC)
    now_utc = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    days = compute_available_days(
        now_utc=now_utc,
        busy_intervals=[],
        confirmed_dates_count={"2026-12-10": 3},  # Thu Dec 10 hits max_per_day=3
        cfg=DEFAULT_BOOKING_CONFIG,
    )
    dates = [d["date"] for d in days]
    assert "2026-12-08" in dates
    assert "2026-12-10" not in dates  # capped out
    tue_starts = [s["start"] for s in days[0]["slots"]]
    assert "2026-12-08T19:00:00Z" not in tue_starts  # 1:00 PM CST < 12h notice
    assert "2026-12-08T19:30:00Z" not in tue_starts  # 1:30 PM CST < 12h notice
    assert tue_starts[0] == "2026-12-08T20:00:00Z"   # 2:00 PM CST == exact 12h notice


def test_subtract_interval():
    t0 = datetime(2026, 12, 8, 19, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=30)
    t2 = t0 + timedelta(minutes=60)
    t3 = t0 + timedelta(minutes=90)
    assert _subtract_interval([(t0, t3)], t1, t2) == [(t0, t1), (t2, t3)]
    assert _subtract_interval([(t1, t2)], t1, t2) == []


def test_full_booking_lifecycle_api(tmp_path: Path):
    db_path = tmp_path / "test_inquiries.db"
    fake_gcal = FakeGoogleCalendarClient()

    async def _no_gmail(client, force_refresh=False):
        return None

    app = FastAPI()
    app.include_router(
        create_booking_router(
            db_path=db_path,
            calendar_token_path=tmp_path / "missing_token.json",
            website_inbox_address="elib@eliburgessconsulting.com",
            get_gmail_access_token=_no_gmail,
            load_pushover_creds=lambda: (None, None),
            load_fanout_endpoints=lambda: (None, None),
            build_reply_mailto=lambda n, e, t, m, ts: f"mailto:{e}",
            calendar_client=fake_gcal,
            config_path=tmp_path / "missing_config.json",
        )
    )
    client = TestClient(app)

    # 1. Fetch open slots
    r_slots = client.get("/api/booking/slots")
    assert r_slots.status_code == 200
    data = r_slots.json()
    assert data["configured"] is True
    assert data["available"] is True
    assert len(data["days"]) >= 1
    first_slot = data["days"][0]["slots"][0]
    second_slot = data["days"][0]["slots"][1]  # adjacent (+30m)

    # 2. Book first slot with chatgpt attribution
    r_book = client.post(
        "/api/booking/book",
        json={
            "name": "Alex Founder",
            "email": "alex@example.com",
            "service_tier": "Business AI Consulting",
            "start_iso": first_slot["start"],
            "visitor_tz": "America/New_York",
            "notes": "Automating research QA workflows",
            "utm_source": "chatgpt.com",
            "referrer": "https://chatgpt.com/",
            "landing_page": "/",
        },
    )
    assert r_book.status_code == 200, r_book.text
    booking = r_book.json()["booking"]
    assert booking["status"] == "confirmed"
    assert booking["meet_url"].startswith("https://meet.google.com/")
    assert booking["manage_url"].startswith(
        "https://www.eliburgessconsulting.com/booking/manage/?token="
    )
    assert "token=" in booking["manage_url"]
    token = booking["manage_url"].split("token=")[1]

    # Verify private attribution is saved in SQLite, NOT leaked into public Google Calendar invite
    ev = list(fake_gcal.events.values())[0]
    assert "chatgpt.com" not in ev["description"]
    assert booking["manage_url"] in ev["description"]
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT utm_source, referrer FROM bookings WHERE manage_token = ?", (token,)).fetchone()
        assert row == ("chatgpt.com", "https://chatgpt.com/")

    # 3. Double-booking the same slot or adjacent slot within 15m buffer returns 409 Conflict
    r_dup = client.post(
        "/api/booking/book",
        json={
            "name": "Other Visitor",
            "email": "other@example.com",
            "service_tier": "Business AI Consulting",
            "start_iso": first_slot["start"],
        },
    )
    assert r_dup.status_code == 409

    r_buf = client.post(
        "/api/booking/book",
        json={
            "name": "Buffer Visitor",
            "email": "buf@example.com",
            "service_tier": "Business AI Consulting",
            "start_iso": second_slot["start"],
        },
    )
    assert r_buf.status_code == 409

    # 4. Self-serve manage lookup
    r_manage = client.get(f"/api/booking/manage/{token}")
    assert r_manage.status_code == 200
    assert r_manage.json()["booking"]["can_modify"] is True

    # 5. Self-serve reschedule to adjacent slot (+30m) succeeds because own booking is excluded!
    r_resched = client.post(
        "/api/booking/reschedule",
        json={"token": token, "new_start_iso": second_slot["start"], "visitor_tz": "America/New_York"},
    )
    assert r_resched.status_code == 200, r_resched.text
    assert r_resched.json()["booking"]["start_iso"] == second_slot["start"]
    assert r_resched.json()["booking"]["meet_url"] == booking["meet_url"]

    # 6. Self-serve cancellation deletes calendar event & marks cancelled
    r_cancel = client.post("/api/booking/cancel", json={"token": token, "reason": "Schedule changed"})
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"
    assert len(fake_gcal.events) == 0

    r_manage_after = client.get(f"/api/booking/manage/{token}")
    assert r_manage_after.status_code == 200
    assert r_manage_after.json()["booking"]["status"] == "cancelled"
    assert r_manage_after.json()["booking"]["can_modify"] is False


def test_main_app_mounts_booking_and_inquiry_attribution(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "main_test.db"
    monkeypatch.setenv("WEBSITE_DB_PATH", str(db_path))
    monkeypatch.setenv("CALENDAR_TOKEN_FILE", str(tmp_path / "missing_cal.json"))
    monkeypatch.setenv("GMAIL_TOKEN_FILE", str(tmp_path / "missing_gmail.json"))

    import importlib
    import main as main_mod

    importlib.reload(main_mod)
    client = TestClient(main_mod.app)

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["booking_configured"] is False

    r_slots = client.get("/api/booking/slots")
    assert r_slots.status_code == 200
    assert r_slots.json()["configured"] is False

    r_inq = client.post(
        "/api/coaching/inquiry",
        json={
            "name": "ChatGPT Lead",
            "email": "lead@example.com",
            "service_tier": "Business AI Consulting",
            "message": "Looking for research workflow automation.",
            "utm_source": "chatgpt.com",
            "referrer": "https://chatgpt.com/",
            "landing_page": "/",
        },
    )
    assert r_inq.status_code == 200
    assert r_inq.json()["ok"] is True

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT utm_source, referrer, landing_page FROM inquiries WHERE email = ?",
            ("lead@example.com",),
        ).fetchone()
        assert row == ("chatgpt.com", "https://chatgpt.com/", "/")


def test_date_overrides_custom_thursday_and_friday_slots():
    # Monday Dec 7, 2026 15:00 UTC (9:00 AM CST)
    now_utc = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    # Simulate external calendar busy blocks matching live schedule:
    # - Thu Dec 10: 10:15-11:15 AM & 12:30-5:00 PM CST
    # - Fri Dec 11: 9:00-10:00 AM & 10:45 AM-2:30 PM CST
    # - Mon Dec 14: 9:00-11:30 AM & 12:00-5:00 PM CST
    # - Wed Dec 16: 11:00 AM-12:00 PM CST (real coaching session)
    calendar_busy = [
        (
            datetime(2026, 12, 10, 16, 15, tzinfo=timezone.utc),
            datetime(2026, 12, 10, 17, 15, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 10, 18, 30, tzinfo=timezone.utc),
            datetime(2026, 12, 10, 23, 0, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 16, 0, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 11, 16, 45, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 20, 30, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 14, 17, 30, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 12, 16, 17, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc),
        ),
    ]
    cfg = load_booking_config(BACKEND_DIR / "booking_config.json")
    days = compute_available_days(
        now_utc=now_utc,
        busy_intervals=calendar_busy,
        booked_intervals=[],
        confirmed_dates_count={},
        cfg=cfg,
    )
    by_date = {d["date"]: [s["start"] for s in d["slots"]] for d in days}

    # Thu Dec 10: 8:00, 8:30, 9:00 AM, 12:00, 12:30 PM, 3:30, 4:00 PM CST
    assert by_date["2026-12-10"] == [
        "2026-12-10T14:00:00Z",
        "2026-12-10T14:30:00Z",
        "2026-12-10T15:00:00Z",
        "2026-12-10T18:00:00Z",
        "2026-12-10T18:30:00Z",
        "2026-12-10T21:30:00Z",
        "2026-12-10T22:00:00Z",
    ]
    # Fri Dec 11: 8:00 AM, 3:00, 3:30, 4:00 PM CST
    assert by_date["2026-12-11"] == [
        "2026-12-11T14:00:00Z",
        "2026-12-11T21:00:00Z",
        "2026-12-11T21:30:00Z",
        "2026-12-11T22:00:00Z",
    ]
    # Mon Dec 14: 8:00 AM and 12:00-4:00 PM CST (every 30m)
    assert by_date["2026-12-14"] == [
        "2026-12-14T14:00:00Z",
        "2026-12-14T18:00:00Z",
        "2026-12-14T18:30:00Z",
        "2026-12-14T19:00:00Z",
        "2026-12-14T19:30:00Z",
        "2026-12-14T20:00:00Z",
        "2026-12-14T20:30:00Z",
        "2026-12-14T21:00:00Z",
        "2026-12-14T21:30:00Z",
        "2026-12-14T22:00:00Z",
    ]
    # Tue Dec 15: 8:00 AM - 12:00 PM CST (slots 8:00..11:30 AM)
    assert by_date["2026-12-15"] == [
        "2026-12-15T14:00:00Z",
        "2026-12-15T14:30:00Z",
        "2026-12-15T15:00:00Z",
        "2026-12-15T15:30:00Z",
        "2026-12-15T16:00:00Z",
        "2026-12-15T16:30:00Z",
        "2026-12-15T17:00:00Z",
        "2026-12-15T17:30:00Z",
    ]
    # Wed Dec 16: 9:00 AM - 1:00 PM CST minus 11:00-12:00 busy (+15m buffer) => 9:00, 9:30, 10:00, 12:30
    assert by_date["2026-12-16"] == [
        "2026-12-16T15:00:00Z",
        "2026-12-16T15:30:00Z",
        "2026-12-16T16:00:00Z",
        "2026-12-16T18:30:00Z",
    ]
    # Thu Dec 17: blacked out completely
    assert "2026-12-17" not in by_date

    # Once a website booking is confirmed at 3:30 PM CST on Thu Dec 10, 3:30 & 4:00 (15m buffer)
    # are blocked even with override_busy=True, while earlier slots remain open.
    days_after_book = compute_available_days(
        now_utc=now_utc,
        busy_intervals=calendar_busy,
        booked_intervals=[
            (
                datetime(2026, 12, 10, 21, 30, tzinfo=timezone.utc),
                datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc),
            )
        ],
        confirmed_dates_count={"2026-12-10": 1},
        cfg=cfg,
    )
    by_date_after = {d["date"]: [s["start"] for s in d["slots"]] for d in days_after_book}
    assert by_date_after["2026-12-10"] == [
        "2026-12-10T14:00:00Z",
        "2026-12-10T14:30:00Z",
        "2026-12-10T15:00:00Z",
        "2026-12-10T18:00:00Z",
        "2026-12-10T18:30:00Z",
    ]


def test_date_overrides_single_time_shorthand_and_blackout_day():
    now_utc = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    cfg = {
        **DEFAULT_BOOKING_CONFIG,
        "date_overrides": {
            "2026-12-08": [],  # Black out Tuesday Dec 8 completely
            "2026-12-09": ["15:00", {"time": "16:00"}],  # Explicit single-slot times on Wednesday
        },
    }
    days = compute_available_days(
        now_utc=now_utc,
        busy_intervals=[],
        confirmed_dates_count={},
        cfg=cfg,
    )
    by_date = {d["date"]: [s["start"] for s in d["slots"]] for d in days}
    assert "2026-12-08" not in by_date
    assert by_date["2026-12-09"] == [
        "2026-12-09T21:00:00Z",
        "2026-12-09T22:00:00Z",
    ]

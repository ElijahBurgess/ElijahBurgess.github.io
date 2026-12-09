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


class FakeReminderEmailSender:
    def __init__(self, fail_times: int = 0):
        self.sent = []
        self.fail_times = fail_times
        self.calls = 0

    async def send_email(self, msg) -> str:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("Transient Gmail 503")
        self.sent.append(msg)
        return f"gmail-msg-{len(self.sent)}"


class FakeReminderSmsSender:
    def __init__(self):
        self.sent = []

    async def send_sms(self, *, to_phone: str, body: str) -> str:
        self.sent.append((to_phone, body))
        return f"sms-msg-{len(self.sent)}"


def test_reminders_lifecycle_email_format_and_worker(tmp_path: Path):
    import asyncio
    from reminders import (
        BookingReminderWorker,
        backfill_missing_reminders,
        init_reminders_db,
        normalize_phone_e164,
        schedule_reminders_for_booking,
    )

    assert normalize_phone_e164("(608) 555-1234") == "+16085551234"
    assert normalize_phone_e164("+44 20 7946 0958") == "+442079460958"
    assert normalize_phone_e164("123") == ""

    db_path = tmp_path / "rem_test.db"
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

    # Pick a slot at least 48 hours out so both 24h and 1h reminders are pending
    slots_data = client.get("/api/booking/slots").json()
    now_utc = datetime.now(timezone.utc)
    chosen = None
    second_choice = None
    for day in slots_data["days"]:
        for s in day["slots"]:
            if _parse_iso_utc(s["start"]) > now_utc + timedelta(hours=36):
                if chosen is None:
                    chosen = s
                elif second_choice is None:
                    second_choice = s
                    break
        if chosen and second_choice:
            break
    assert chosen is not None and second_choice is not None

    r_book = client.post(
        "/api/booking/book",
        json={
            "name": "Jordan Client",
            "email": "jordan@example.com",
            "service_tier": "Business AI Consulting",
            "start_iso": chosen["start"],
            "visitor_tz": "America/New_York",
            "phone": "608-555-0199",
            "sms_opt_in": True,
        },
    )
    assert r_book.status_code == 200, r_book.text
    token = r_book.json()["booking"]["manage_url"].split("token=")[1]

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT channel, offset_minutes, status, scheduled_for_ts FROM booking_reminders ORDER BY offset_minutes DESC"
        ).fetchall()
        booking_row = conn.execute("SELECT id, phone, sms_opt_in FROM bookings").fetchone()

    assert booking_row[1] == "+16085550199"
    assert booking_row[2] == 1
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("email", 1440, "pending"),
        ("email", 60, "pending"),
    ]
    sched_24h_ts = rows[0][3]
    sched_1h_ts = rows[1][3]

    # Worker sends the 24h email right when due (idempotent on second poll)
    fake_email = FakeReminderEmailSender()
    worker = BookingReminderWorker(
        db_path=db_path,
        load_config=lambda: dict(DEFAULT_BOOKING_CONFIG),
        email_sender=fake_email,
    )
    stats1 = asyncio.run(worker.process_due_reminders(now_ts=sched_24h_ts + 5))
    assert stats1["sent"] == 1
    assert len(fake_email.sent) == 1
    sent_msg = fake_email.sent[0]
    assert sent_msg["From"] == "Eli Burgess <elib@eliburgessconsulting.com>"
    assert sent_msg["Reply-To"] == "Eli Burgess <elib@eliburgessconsulting.com>"
    assert "jordan@example.com" in sent_msg["To"]
    assert "Tomorrow" in sent_msg["Subject"]
    plain_part = sent_msg.get_body(preferencelist=("plain",)).get_content()
    html_part = sent_msg.get_body(preferencelist=("html",)).get_content()
    assert "https://meet.google.com/" in plain_part
    assert f"/booking/manage/?token={token}" in plain_part
    assert "Join Google Meet" in html_part

    # Second poll at same timestamp does not duplicate
    stats_dup = asyncio.run(worker.process_due_reminders(now_ts=sched_24h_ts + 10))
    assert stats_dup["sent"] == 0
    assert len(fake_email.sent) == 1

    # Reschedule cancels old pending 1h reminder and inserts fresh pending 24h + 1h rows
    r_resched = client.post(
        "/api/booking/reschedule",
        json={"token": token, "new_start_iso": second_choice["start"]},
    )
    assert r_resched.status_code == 200, r_resched.text
    with sqlite3.connect(db_path) as conn:
        pending_after_resched = conn.execute(
            "SELECT offset_minutes FROM booking_reminders WHERE status = 'pending' ORDER BY offset_minutes DESC"
        ).fetchall()
        cancelled_after_resched = conn.execute(
            "SELECT offset_minutes FROM booking_reminders WHERE status = 'cancelled'"
        ).fetchall()
    assert [r[0] for r in pending_after_resched] == [1440, 60]
    assert [r[0] for r in cancelled_after_resched] == [60]

    # Cancel booking cancels all pending reminders
    r_cancel = client.post("/api/booking/cancel", json={"token": token})
    assert r_cancel.status_code == 200
    with sqlite3.connect(db_path) as conn:
        pending_after_cancel = conn.execute(
            "SELECT COUNT(*) FROM booking_reminders WHERE status = 'pending'"
        ).fetchone()[0]
    assert pending_after_cancel == 0

    # Short-notice booking + stale grace window + retry/backoff + SMS opt-in + backfill
    db2 = tmp_path / "edge_cases.db"
    from booking import init_booking_db
    init_booking_db(db2)
    init_reminders_db(db2)
    now_edge = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    start_16h = now_edge + timedelta(hours=16)  # inside 24h window -> 24h skipped, 1h pending
    cfg_sms = {
        **DEFAULT_BOOKING_CONFIG,
        "reminders": {
            **DEFAULT_BOOKING_CONFIG["reminders"],
            "email_offsets_min": [1440, 60],
            "sms_offsets_min": [60],
        },
    }
    with sqlite3.connect(db2) as conn:
        cur = conn.execute(
            """
            INSERT INTO bookings (
                created_at, updated_at, manage_token, status, google_event_id, meet_url,
                start_iso, end_iso, duration_min, visitor_tz, name, email, service_tier,
                phone, sms_opt_in, sms_opt_in_at
            ) VALUES (?, ?, 'tok_123456789012345678901234', 'confirmed', 'ev1', 'https://meet.google.com/xyz-abcd-efg',
                      ?, ?, 30, 'America/Chicago', 'Sam Tester', 'sam@example.com', '1-on-1 Coaching',
                      '+16085550100', 1, ?)
            """,
            (
                now_edge.timestamp(),
                now_edge.timestamp(),
                start_16h.strftime("%Y-%m-%dT%H:%M:%SZ"),
                (start_16h + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                now_edge.timestamp(),
            ),
        )
        bid = int(cur.lastrowid)

    # Backfill creates rows idempotently (24h skipped, 1h email + 1h sms pending)
    n_created = backfill_missing_reminders(db2, cfg_sms, now_ts=now_edge.timestamp())
    assert n_created == 2
    assert backfill_missing_reminders(db2, cfg_sms, now_ts=now_edge.timestamp()) == 0

    with sqlite3.connect(db2) as conn:
        statuses = conn.execute(
            "SELECT channel, offset_minutes, status FROM booking_reminders WHERE booking_id = ? ORDER BY channel, offset_minutes",
            (bid,),
        ).fetchall()
    assert statuses == [
        ("email", 60, "pending"),
        ("email", 1440, "skipped"),
        ("sms", 60, "pending"),
    ]

    # Test transient email failure -> retry -> succeed, plus SMS dispatch
    flaky_email = FakeReminderEmailSender(fail_times=1)
    fake_sms = FakeReminderSmsSender()
    worker2 = BookingReminderWorker(
        db_path=db2,
        load_config=lambda: cfg_sms,
        email_sender=flaky_email,
        sms_sender=fake_sms,
    )
    due_1h = (start_16h - timedelta(minutes=60)).timestamp()
    s1 = asyncio.run(worker2.process_due_reminders(now_ts=due_1h + 1))
    assert s1["retried"] == 1
    assert s1["sent"] == 1  # SMS succeeded immediately
    assert len(fake_sms.sent) == 1
    assert fake_sms.sent[0][0] == "+16085550100"
    assert "Reply STOP to opt out." in fake_sms.sent[0][1]

    # Retry succeeds 2+ minutes later
    s2 = asyncio.run(worker2.process_due_reminders(now_ts=due_1h + 130))
    assert s2["sent"] == 1
    assert len(flaky_email.sent) == 1

    # Stale reminder past grace window (e.g. 2 hours late) is skipped instead of sent
    with sqlite3.connect(db2) as conn:
        start_late = now_edge + timedelta(hours=30)
        cur = conn.execute(
            """
            INSERT INTO bookings (
                created_at, updated_at, manage_token, status, google_event_id, meet_url,
                start_iso, end_iso, duration_min, visitor_tz, name, email, service_tier
            ) VALUES (?, ?, 'tok_stale_1234567890123456789', 'confirmed', 'ev2', 'https://meet.google.com/aaa-bbbb-ccc',
                      ?, ?, 30, 'America/Chicago', 'Stale Case', 'stale@example.com', '1-on-1 Coaching')
            """,
            (
                now_edge.timestamp(),
                now_edge.timestamp(),
                start_late.strftime("%Y-%m-%dT%H:%M:%SZ"),
                (start_late + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        schedule_reminders_for_booking(
            conn,
            booking_id=int(cur.lastrowid),
            start_dt_utc=start_late,
            now_ts=now_edge.timestamp(),
            cfg=DEFAULT_BOOKING_CONFIG,
        )
    due_24h_stale = (start_late - timedelta(hours=24)).timestamp()
    s_stale = asyncio.run(worker2.process_due_reminders(now_ts=due_24h_stale + 3600))
    assert s_stale["skipped"] == 1
    assert s_stale["sent"] == 0

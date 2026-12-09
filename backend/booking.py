"""
Self-Hosted Google Calendar & Google Meet Booking Engine for eliburgessconsulting.com
Mounted onto FastAPI app in backend/main.py (deployed on CT 104 /opt/apps/website-api).

Uses Google Calendar REST API v3 directly via httpx (zero extra SDK dependencies):
- freeBusy.query for live multi-calendar conflict detection
- events.insert with conferenceDataVersion=1 & sendUpdates=all for auto Google Meet + invites
- events.patch & events.delete for 1-click self-serve reschedule & cancellation
"""

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, format_datetime, make_msgid
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, field_validator

from reminders import (
    DEFAULT_REMINDER_CONFIG,
    cancel_reminders_for_booking,
    init_reminders_db,
    normalize_phone_e164,
    schedule_reminders_for_booking,
)

logger = logging.getLogger("website-api.booking")

_EMAIL_RE = re.compile(r"^[^@\s\r\n<>]+@[^@\s\r\n<>]+\.[^@\s\r\n<>]+$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{24,128}$")

# Default schedule: Tuesday (1) & Thursday (3), 1:00 PM - 4:30 PM America/Chicago
DEFAULT_BOOKING_CONFIG: Dict[str, Any] = {
    "host_name": "Eli Burgess",
    "host_email": "elijahpb@gmail.com",
    "from_email": "elib@eliburgessconsulting.com",
    "host_timezone": "America/Chicago",
    "site_url": "https://www.eliburgessconsulting.com",
    "primary_calendar_id": "primary",
    "check_calendars": ["primary"],
    "duration_min": 30,
    "slot_step_min": 30,
    "buffer_min": 15,
    "min_notice_hours": 12,
    "horizon_days": 14,
    "max_per_day": 3,
    "weekly_schedule": {
        "1": [{"start": "13:00", "end": "16:30"}],  # Tuesday
        "3": [{"start": "13:00", "end": "16:30"}],  # Thursday
    },
    "date_overrides": {},
    "reminders": dict(DEFAULT_REMINDER_CONFIG),
}


def load_booking_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """
    Loads booking settings with defaults, optionally overridden by JSON config file
    (e.g., /opt/apps/website-api/booking_config.json or backend/booking_config.json)
    and environment variables.
    """
    cfg = json.loads(json.dumps(DEFAULT_BOOKING_CONFIG))
    if config_path is not None:
        path = config_path
    elif os.environ.get("BOOKING_CONFIG_FILE"):
        path = Path(os.environ["BOOKING_CONFIG_FILE"])
    else:
        prod_path = Path("/opt/apps/website-api/booking_config.json")
        local_path = Path(__file__).resolve().parent / "booking_config.json"
        path = prod_path if prod_path.is_file() else local_path

    if path.is_file():
        try:
            overrides = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(overrides, dict):
                date_ov = overrides.get("date_overrides")
                rem_ov = overrides.get("reminders")
                cfg.update(overrides)
                if isinstance(date_ov, dict):
                    merged_dates = dict(DEFAULT_BOOKING_CONFIG.get("date_overrides", {}))
                    merged_dates.update(date_ov)
                    cfg["date_overrides"] = merged_dates
                if isinstance(rem_ov, dict):
                    merged_rem = dict(DEFAULT_REMINDER_CONFIG)
                    merged_rem.update(rem_ov)
                    cfg["reminders"] = merged_rem
        except Exception as exc:
            logger.warning("Failed reading booking_config.json: %s", type(exc).__name__)

    if os.environ.get("BOOKING_HOST_EMAIL"):
        cfg["host_email"] = os.environ["BOOKING_HOST_EMAIL"].strip()
    if os.environ.get("BOOKING_FROM_EMAIL"):
        cfg["from_email"] = os.environ["BOOKING_FROM_EMAIL"].strip()
    if os.environ.get("BOOKING_SITE_URL"):
        cfg["site_url"] = os.environ["BOOKING_SITE_URL"].strip().rstrip("/")
    if os.environ.get("BOOKING_CALENDAR_ID"):
        cfg["primary_calendar_id"] = os.environ["BOOKING_CALENDAR_ID"].strip()
    if os.environ.get("BOOKING_CHECK_CALENDARS"):
        cals = [c.strip() for c in os.environ["BOOKING_CHECK_CALENDARS"].split(",") if c.strip()]
        if cals:
            cfg["check_calendars"] = cals

    return cfg


def _clean_text(val: Optional[str], max_len: int = 200) -> str:
    if not val:
        return ""
    s = re.sub(r"[\r\n]+", " ", str(val)).strip()
    return s[:max_len]


def _parse_iso_utc(iso_str: str) -> datetime:
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _subtract_interval(
    intervals: List[Tuple[datetime, datetime]],
    cut_start: datetime,
    cut_end: datetime,
) -> List[Tuple[datetime, datetime]]:
    """Removes [cut_start, cut_end] from a list of busy intervals (used when rescheduling own slot)."""
    result: List[Tuple[datetime, datetime]] = []
    for start, end in intervals:
        if end <= cut_start or start >= cut_end:
            result.append((start, end))
        else:
            if start < cut_start:
                result.append((start, cut_start))
            if end > cut_end:
                result.append((cut_end, end))
    return result


def _format_human_time(dt_utc: datetime, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, Exception):
        tz = ZoneInfo("America/Chicago")
    local = dt_utc.astimezone(tz)
    return local.strftime("%a, %b %-d, %Y at %-I:%M %p %Z")


def _format_attribution_lines(
    utm_source: str,
    utm_medium: str,
    utm_campaign: str,
    referrer: str,
    landing_page: str,
) -> str:
    parts: List[str] = []
    if utm_source:
        src = utm_source
        if utm_medium:
            src += f" / {utm_medium}"
        if utm_campaign:
            src += f" ({utm_campaign})"
        parts.append(f"Source: {src}")
    if referrer:
        parts.append(f"Referrer: {referrer}")
    if landing_page:
        parts.append(f"Landing: {landing_page}")
    return "\n".join(parts)


def compute_available_days(
    *,
    now_utc: datetime,
    busy_intervals: List[Tuple[datetime, datetime]],
    confirmed_dates_count: Dict[str, int],
    cfg: Dict[str, Any],
    booked_intervals: Optional[List[Tuple[datetime, datetime]]] = None,
) -> List[Dict[str, Any]]:
    """
    Pure slot-generation engine (DST-safe, buffer-aware, notice-aware, daily-cap-aware).
    Supports date-specific custom windows/times via cfg["date_overrides"]["YYYY-MM-DD"].
    Returns list of day dicts: [{"date": "YYYY-MM-DD", "weekday": "Tue", "slots": [...]}].
    """
    host_tz = ZoneInfo(cfg["host_timezone"])
    duration = timedelta(minutes=int(cfg["duration_min"]))
    step = timedelta(minutes=int(cfg["slot_step_min"]))
    buffer_td = timedelta(minutes=int(cfg["buffer_min"]))
    earliest_utc = now_utc + timedelta(hours=float(cfg["min_notice_hours"]))
    horizon_days = int(cfg["horizon_days"])
    max_per_day = int(cfg["max_per_day"])
    weekly_schedule = cfg.get("weekly_schedule", {})
    date_overrides = cfg.get("date_overrides") or {}

    padded_calendar_busy: List[Tuple[datetime, datetime]] = [
        (b_start - buffer_td, b_end + buffer_td) for b_start, b_end in busy_intervals
    ]
    padded_booked: List[Tuple[datetime, datetime]] = [
        (b_start - buffer_td, b_end + buffer_td) for b_start, b_end in (booked_intervals or [])
    ]
    padded_all_busy: List[Tuple[datetime, datetime]] = padded_calendar_busy + padded_booked

    today_local = now_utc.astimezone(host_tz).date()
    days_out: List[Dict[str, Any]] = []

    for offset in range(horizon_days + 1):
        d: date = today_local + timedelta(days=offset)
        date_str = d.isoformat()
        if isinstance(date_overrides, dict) and date_str in date_overrides:
            windows = date_overrides.get(date_str) or []
        else:
            day_key = str(d.weekday())
            windows = weekly_schedule.get(day_key) or []
        if not windows:
            continue

        if confirmed_dates_count.get(date_str, 0) >= max_per_day:
            continue

        slots_by_start: Dict[str, Dict[str, str]] = {}
        for raw_win in windows:
            win: Dict[str, Any]
            if isinstance(raw_win, str):
                win = {"time": raw_win}
            elif isinstance(raw_win, dict):
                win = raw_win
            else:
                continue

            override_busy = bool(win.get("override_busy", False))
            active_busy = padded_booked if override_busy else padded_all_busy

            if "time" in win and "end" not in win:
                try:
                    sh, sm = (int(x) for x in str(win["time"]).split(":"))
                except Exception:
                    continue
                slot_start_local = datetime.combine(d, dt_time(sh, sm), tzinfo=host_tz)
                slot_start_utc = slot_start_local.astimezone(timezone.utc)
                slot_end_utc = slot_start_utc + duration
                if slot_start_utc >= earliest_utc:
                    conflict = any(
                        slot_start_utc < pb_end and slot_end_utc > pb_start
                        for pb_start, pb_end in active_busy
                    )
                    if not conflict:
                        start_key = _format_iso_utc(slot_start_utc)
                        slots_by_start[start_key] = {
                            "start": start_key,
                            "end": _format_iso_utc(slot_end_utc),
                        }
                continue

            try:
                sh, sm = (int(x) for x in str(win["start"]).split(":"))
                eh, em = (int(x) for x in str(win["end"]).split(":"))
            except Exception:
                continue

            win_start_local = datetime.combine(d, dt_time(sh, sm), tzinfo=host_tz)
            win_end_local = datetime.combine(d, dt_time(eh, em), tzinfo=host_tz)
            win_end_utc = win_end_local.astimezone(timezone.utc)

            cursor_local = win_start_local
            while True:
                slot_start_utc = cursor_local.astimezone(timezone.utc)
                slot_end_utc = slot_start_utc + duration
                if slot_end_utc > win_end_utc:
                    break

                if slot_start_utc >= earliest_utc:
                    conflict = any(
                        slot_start_utc < pb_end and slot_end_utc > pb_start
                        for pb_start, pb_end in active_busy
                    )
                    if not conflict:
                        start_key = _format_iso_utc(slot_start_utc)
                        slots_by_start[start_key] = {
                            "start": start_key,
                            "end": _format_iso_utc(slot_end_utc),
                        }

                cursor_local = (
                    datetime.combine(
                        cursor_local.date(),
                        cursor_local.time(),
                    )
                    + step
                ).replace(tzinfo=host_tz)

        if slots_by_start:
            day_slots = [slots_by_start[k] for k in sorted(slots_by_start)]
            days_out.append(
                {
                    "date": date_str,
                    "weekday": d.strftime("%a"),
                    "slots": day_slots,
                }
            )

    return days_out


def init_booking_db(db_path: Path) -> None:
    """Creates bookings table & indexes safely in WAL mode."""
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bookings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    manage_token TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'confirmed',
                    google_event_id TEXT DEFAULT '',
                    meet_url TEXT DEFAULT '',
                    start_iso TEXT NOT NULL,
                    end_iso TEXT NOT NULL,
                    duration_min INTEGER NOT NULL DEFAULT 30,
                    visitor_tz TEXT DEFAULT '',
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    service_tier TEXT NOT NULL,
                    notes TEXT DEFAULT '',
                    utm_source TEXT DEFAULT '',
                    utm_medium TEXT DEFAULT '',
                    utm_campaign TEXT DEFAULT '',
                    referrer TEXT DEFAULT '',
                    landing_page TEXT DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bookings_start_status ON bookings(start_iso, status)"
            )
    except Exception as exc:
        logger.warning("init_booking_db skipped: %s", type(exc).__name__)
    init_reminders_db(db_path)


class BookingCreateRequest(BaseModel):
    name: str
    email: str
    service_tier: Optional[str] = "Business AI Consulting"
    start_iso: str
    visitor_tz: Optional[str] = ""
    notes: Optional[str] = ""
    phone: Optional[str] = ""
    sms_opt_in: bool = False
    website_url: Optional[str] = ""
    utm_source: Optional[str] = ""
    utm_medium: Optional[str] = ""
    utm_campaign: Optional[str] = ""
    referrer: Optional[str] = ""
    landing_page: Optional[str] = ""

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        s = _clean_text(v, 200)
        if not s:
            raise ValueError("Name is required.")
        return s

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        s = v.strip()
        if not (len(s) <= 254 and _EMAIL_RE.match(s)):
            raise ValueError("A valid email address is required.")
        return s

    @field_validator("service_tier")
    @classmethod
    def validate_tier(cls, v: Optional[str]) -> str:
        return _clean_text(v, 120) or "Business AI Consulting"

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, v: Optional[str]) -> str:
        if not v:
            return ""
        return str(v).strip()[:1500]

    @field_validator("visitor_tz")
    @classmethod
    def validate_tz(cls, v: Optional[str]) -> str:
        if not v:
            return ""
        s = _clean_text(v, 64)
        try:
            ZoneInfo(s)
            return s
        except Exception:
            return ""

    @field_validator("start_iso")
    @classmethod
    def validate_start_iso(cls, v: str) -> str:
        try:
            dt = _parse_iso_utc(v)
        except Exception as exc:
            raise ValueError("Invalid ISO-8601 start time.") from exc
        return _format_iso_utc(dt)


class BookingRescheduleRequest(BaseModel):
    token: str
    new_start_iso: str
    visitor_tz: Optional[str] = ""

    @field_validator("token")
    @classmethod
    def validate_token(cls, v: str) -> str:
        s = v.strip()
        if not _TOKEN_RE.match(s):
            raise ValueError("Invalid booking token.")
        return s

    @field_validator("new_start_iso")
    @classmethod
    def validate_new_start(cls, v: str) -> str:
        try:
            dt = _parse_iso_utc(v)
        except Exception as exc:
            raise ValueError("Invalid ISO-8601 start time.") from exc
        return _format_iso_utc(dt)

    @field_validator("visitor_tz")
    @classmethod
    def validate_tz(cls, v: Optional[str]) -> str:
        if not v:
            return ""
        s = _clean_text(v, 64)
        try:
            ZoneInfo(s)
            return s
        except Exception:
            return ""


class BookingCancelRequest(BaseModel):
    token: str
    reason: Optional[str] = ""

    @field_validator("token")
    @classmethod
    def validate_token(cls, v: str) -> str:
        s = v.strip()
        if not _TOKEN_RE.match(s):
            raise ValueError("Invalid booking token.")
        return s

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, v: Optional[str]) -> str:
        if not v:
            return ""
        return str(v).strip()[:500]


class GoogleCalendarClient:
    """Lightweight async Google Calendar v3 REST client using OAuth2 refresh tokens."""

    def __init__(self, token_path: Path):
        self.token_path = token_path
        self._token_lock = asyncio.Lock()
        self._cached_access_token: Optional[str] = None
        self._cached_expires_at: float = 0.0
        self._freebusy_cache: Optional[Tuple[float, str, List[Tuple[datetime, datetime]]]] = None
        self._freebusy_ttl_sec: float = 15.0

    def is_configured(self) -> bool:
        return self.token_path.is_file()

    def invalidate_cache(self) -> None:
        self._freebusy_cache = None

    async def get_access_token(
        self, client: httpx.AsyncClient, force_refresh: bool = False
    ) -> Optional[str]:
        if not self.token_path.is_file():
            return None

        async with self._token_lock:
            now = time.time()
            if (
                not force_refresh
                and self._cached_access_token
                and now < self._cached_expires_at - 120
            ):
                return self._cached_access_token

            try:
                tok_data = json.loads(self.token_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed reading calendar token file: %s", type(exc).__name__)
                return None

            client_id = tok_data.get("client_id")
            client_secret = tok_data.get("client_secret")
            refresh_token = tok_data.get("refresh_token")
            if not (client_id and client_secret and refresh_token):
                return None

            resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            resp.raise_for_status()
            refreshed = resp.json()
            access_token = refreshed.get("access_token")
            expires_in = float(refreshed.get("expires_in", 3500))
            if not access_token:
                return None

            self._cached_access_token = access_token
            self._cached_expires_at = now + expires_in

            try:
                tok_data["access_token"] = access_token
                tok_data["expires_in"] = int(expires_in)
                tmp_path = self.token_path.with_suffix(".json.tmp")
                tmp_path.write_text(json.dumps(tok_data, indent=2), encoding="utf-8")
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, self.token_path)
            except OSError:
                pass

            return access_token

    async def _authed_request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> httpx.Response:
        token = await self.get_access_token(client, force_refresh=False)
        if not token:
            raise RuntimeError("Calendar OAuth token is not configured.")
        resp = await client.request(
            method,
            url,
            params=params,
            json=json_body,
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code == 401:
            token = await self.get_access_token(client, force_refresh=True)
            if token:
                resp = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers={"Authorization": f"Bearer {token}"},
                )
        return resp

    async def query_freebusy(
        self,
        time_min_utc: datetime,
        time_max_utc: datetime,
        calendar_ids: List[str],
        *,
        use_cache: bool = True,
    ) -> List[Tuple[datetime, datetime]]:
        cache_key = f"{','.join(sorted(calendar_ids))}:{time_min_utc.strftime('%Y-%m-%dT%H')}:{time_max_utc.strftime('%Y-%m-%dT%H')}"
        now = time.time()
        if (
            use_cache
            and self._freebusy_cache
            and self._freebusy_cache[1] == cache_key
            and (now - self._freebusy_cache[0]) < self._freebusy_ttl_sec
        ):
            return list(self._freebusy_cache[2])

        body = {
            "timeMin": _format_iso_utc(time_min_utc),
            "timeMax": _format_iso_utc(time_max_utc),
            "items": [{"id": cid} for cid in calendar_ids],
        }
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await self._authed_request(
                client,
                "POST",
                "https://www.googleapis.com/calendar/v3/freeBusy",
                json_body=body,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Google freeBusy returned HTTP {resp.status_code}")
            data = resp.json()

        busy_list: List[Tuple[datetime, datetime]] = []
        calendars = data.get("calendars") or {}
        for cid, info in calendars.items():
            if info.get("errors"):
                logger.warning("Google freeBusy error for calendar %s: %s", cid, info.get("errors"))
                continue
            for item in info.get("busy") or []:
                try:
                    busy_list.append(
                        (_parse_iso_utc(item["start"]), _parse_iso_utc(item["end"]))
                    )
                except Exception:
                    pass

        self._freebusy_cache = (now, cache_key, list(busy_list))
        return busy_list

    async def create_event(
        self,
        *,
        calendar_id: str,
        summary: str,
        description: str,
        start_iso: str,
        end_iso: str,
        host_tz: str,
        attendee_email: str,
        attendee_name: str,
        request_id: str,
    ) -> Tuple[str, str]:
        """Creates a Google Calendar event with auto-generated Google Meet link and invite email."""
        url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
        body = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_iso, "timeZone": host_tz},
            "end": {"dateTime": end_iso, "timeZone": host_tz},
            "attendees": [
                {"email": attendee_email, "displayName": attendee_name},
            ],
            "conferenceData": {
                "createRequest": {
                    "requestId": request_id[:64],
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            },
            "reminders": {"useDefault": True},
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await self._authed_request(
                client,
                "POST",
                url,
                params={"conferenceDataVersion": "1", "sendUpdates": "all"},
                json_body=body,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Google events.insert returned HTTP {resp.status_code}")
            data = resp.json()

        event_id = str(data.get("id") or "")
        meet_url = str(data.get("hangoutLink") or "")
        if not meet_url:
            for ep in (data.get("conferenceData") or {}).get("entryPoints") or []:
                if ep.get("entryPointType") == "video" and ep.get("uri"):
                    meet_url = str(ep["uri"])
                    break
        return event_id, meet_url

    async def patch_event(
        self,
        *,
        calendar_id: str,
        event_id: str,
        start_iso: str,
        end_iso: str,
        host_tz: str,
        description: str,
    ) -> str:
        """Reschedules an existing Google Calendar event while preserving its Google Meet link."""
        url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}"
        body = {
            "start": {"dateTime": start_iso, "timeZone": host_tz},
            "end": {"dateTime": end_iso, "timeZone": host_tz},
            "description": description,
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await self._authed_request(
                client,
                "PATCH",
                url,
                params={"sendUpdates": "all"},
                json_body=body,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Google events.patch returned HTTP {resp.status_code}")
            data = resp.json()
        meet_url = str(data.get("hangoutLink") or "")
        if not meet_url:
            for ep in (data.get("conferenceData") or {}).get("entryPoints") or []:
                if ep.get("entryPointType") == "video" and ep.get("uri"):
                    meet_url = str(ep["uri"])
                    break
        return meet_url

    async def delete_event(self, *, calendar_id: str, event_id: str) -> None:
        """Deletes/cancels a Google Calendar event and notifies attendees."""
        if not event_id:
            return
        url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await self._authed_request(
                client,
                "DELETE",
                url,
                params={"sendUpdates": "all"},
            )
            if resp.status_code not in (200, 204, 404, 410):
                raise RuntimeError(f"Google events.delete returned HTTP {resp.status_code}")


def create_booking_router(
    *,
    db_path: Path,
    calendar_token_path: Path,
    website_inbox_address: str,
    get_gmail_access_token: Callable[[httpx.AsyncClient, bool], Awaitable[Optional[str]]],
    load_pushover_creds: Callable[[], Tuple[Optional[str], Optional[str]]],
    load_fanout_endpoints: Callable[[], Tuple[Optional[str], Optional[str]]],
    build_reply_mailto: Callable[[str, str, str, str, float], str],
    calendar_client: Optional[GoogleCalendarClient] = None,
    config_path: Optional[Path] = None,
) -> APIRouter:
    """Factory creating the FastAPI router for self-hosted meeting scheduling."""
    init_booking_db(db_path)
    router = APIRouter(prefix="/api/booking", tags=["booking"])
    gcal = calendar_client or GoogleCalendarClient(calendar_token_path)
    mutation_lock = asyncio.Lock()

    book_rate_limits: Dict[str, List[float]] = defaultdict(list)
    manage_rate_limits: Dict[str, List[float]] = defaultdict(list)

    def _client_ip(request: Request) -> str:
        return (
            request.headers.get("CF-Connecting-IP")
            or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or (request.client.host if request.client else "unknown")
        )

    def _allow_rate(
        bucket: Dict[str, List[float]], ip: str, max_reqs: int, window_sec: float = 600.0
    ) -> bool:
        now = time.time()
        if len(bucket) > 1000:
            for k in [k for k, v in bucket.items() if not v or now - v[-1] >= window_sec]:
                bucket.pop(k, None)
        valid = [t for t in bucket[ip] if now - t < window_sec]
        bucket[ip] = valid
        if len(valid) >= max_reqs:
            return False
        bucket[ip].append(now)
        return True

    def _build_event_description(
        *,
        host_name: str,
        duration_min: int,
        name: str,
        email: str,
        service_tier: str,
        notes: str,
        start_dt_utc: datetime,
        visitor_tz: str,
        host_tz: str,
        manage_url: str,
    ) -> str:
        host_time_str = _format_human_time(start_dt_utc, host_tz)
        lines = [
            f"{duration_min}-Minute Intro Consult with {host_name}",
            f"Topic: {service_tier}",
            f"Booked by: {name} ({email})",
            f"Time (Central): {host_time_str}",
        ]
        if visitor_tz and visitor_tz != host_tz:
            lines.append(f"Time ({visitor_tz}): {_format_human_time(start_dt_utc, visitor_tz)}")
        if notes:
            lines.extend(["", f"Notes: {notes}"])
        lines.extend(
            [
                "",
                "Need to reschedule or cancel?",
                manage_url,
            ]
        )
        return "\n".join(lines)

    def _load_local_confirmed_bookings(
        exclude_booking_id: Optional[int], host_tz: ZoneInfo
    ) -> Tuple[List[Tuple[datetime, datetime]], Dict[str, int]]:
        intervals: List[Tuple[datetime, datetime]] = []
        date_counts: Dict[str, int] = defaultdict(int)
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, start_iso, end_iso FROM bookings WHERE status = 'confirmed'"
            ).fetchall()
        for r in rows:
            if exclude_booking_id is not None and int(r["id"]) == exclude_booking_id:
                continue
            try:
                s_dt = _parse_iso_utc(r["start_iso"])
                e_dt = _parse_iso_utc(r["end_iso"])
                intervals.append((s_dt, e_dt))
                local_date = s_dt.astimezone(host_tz).date().isoformat()
                date_counts[local_date] += 1
            except Exception:
                pass
        return intervals, date_counts

    async def _fetch_live_days(
        *,
        cfg: Dict[str, Any],
        use_cache: bool,
        exclude_booking: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        now_utc = datetime.now(timezone.utc)
        host_tz = ZoneInfo(cfg["host_timezone"])
        horizon_days = int(cfg["horizon_days"])

        time_min = now_utc - timedelta(hours=2)
        time_max = now_utc + timedelta(days=horizon_days + 2)
        calendar_ids = cfg.get("check_calendars") or [cfg["primary_calendar_id"]]

        busy_intervals = await gcal.query_freebusy(
            time_min, time_max, calendar_ids, use_cache=use_cache
        )

        exclude_id: Optional[int] = None
        if exclude_booking:
            exclude_id = int(exclude_booking["id"])
            try:
                old_start = _parse_iso_utc(exclude_booking["start_iso"])
                old_end = _parse_iso_utc(exclude_booking["end_iso"])
                busy_intervals = _subtract_interval(busy_intervals, old_start, old_end)
            except Exception:
                pass

        local_intervals, date_counts = _load_local_confirmed_bookings(exclude_id, host_tz)

        return compute_available_days(
            now_utc=now_utc,
            busy_intervals=busy_intervals,
            booked_intervals=local_intervals,
            confirmed_dates_count=date_counts,
            cfg=cfg,
        )

    async def _notify_booking_event(
        *,
        event_kind: str,  # "booked" | "rescheduled" | "cancelled"
        booking_id: int,
        created_ts: float,
        name: str,
        email: str,
        service_tier: str,
        start_dt_utc: datetime,
        visitor_tz: str,
        host_tz: str,
        meet_url: str,
        manage_url: str,
        notes: str,
        utm_source: str = "",
        utm_medium: str = "",
        utm_campaign: str = "",
        referrer: str = "",
        landing_page: str = "",
        extra_note: str = "",
    ) -> None:
        time_cst = _format_human_time(start_dt_utc, host_tz)
        time_vis = (
            _format_human_time(start_dt_utc, visitor_tz)
            if visitor_tz and visitor_tz != host_tz
            else ""
        )
        attr_block = _format_attribution_lines(
            utm_source, utm_medium, utm_campaign, referrer, landing_page
        )

        label_map = {
            "booked": "Booked 30m Call",
            "rescheduled": "Rescheduled Call",
            "cancelled": "Cancelled Call",
        }
        prefix = label_map.get(event_kind, "Booking Update")
        subject = f"{prefix} ({service_tier}) — {name}"

        lines = [
            f"Name:  {name}",
            f"Email: {email}",
            f"Topic: {service_tier}",
            f"Time:  {time_cst}",
        ]
        if time_vis:
            lines.append(f"Visitor TZ ({visitor_tz}): {time_vis}")
        if meet_url and event_kind != "cancelled":
            lines.append(f"Google Meet: {meet_url}")
        if notes:
            lines.append(f"Notes: {notes}")
        if extra_note:
            lines.append(extra_note)
        if attr_block:
            lines.append(attr_block)
        if event_kind != "cancelled":
            lines.append(f"Manage link: {manage_url}")

        body_text = "\n".join(lines)

        async def _pushover() -> None:
            user_key, api_token = load_pushover_creds()
            if not (user_key and api_token):
                return
            reply_mailto = build_reply_mailto(
                name,
                email,
                f"{prefix}: {service_tier}",
                f"Scheduled for {time_cst}. {notes}",
                created_ts,
            )
            try:
                async with httpx.AsyncClient(timeout=4.0) as client:
                    await client.post(
                        "https://api.pushover.net/1/messages.json",
                        data={
                            "token": api_token,
                            "user": user_key,
                            "title": f"{prefix}: {name} ({service_tier})"[:250],
                            "message": body_text[:950],
                            "url": reply_mailto,
                            "url_title": f"Reply to {email}"[:100],
                        },
                    )
            except Exception as exc:
                logger.warning("Pushover booking notification failed: %s", type(exc).__name__)

        async def _gmail_import() -> None:
            try:
                dt_now = datetime.fromtimestamp(created_ts, tz=ZoneInfo(host_tz))
                mime_msg = EmailMessage()
                mime_msg["From"] = formataddr((f"{name} (Website Booking)", email))
                mime_msg["To"] = formataddr(("Eli Burgess", website_inbox_address))
                mime_msg["Reply-To"] = formataddr((name, email))
                mime_msg["Subject"] = subject
                mime_msg["Date"] = format_datetime(dt_now)
                mime_msg["Message-ID"] = make_msgid(
                    idstring=f"booking-{event_kind}-{booking_id}-{int(created_ts)}",
                    domain="eliburgessconsulting.com",
                )
                mime_msg.set_content(
                    f"{prefix} via eliburgessconsulting.com:\n\n"
                    f"{body_text}\n\n"
                    "------------------------------------------------------------\n"
                    f"(Hit Reply in Gmail to respond directly to {email})"
                )
                raw_b64 = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")
                import_url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/import?neverMarkSpam=true&internalDateSource=dateHeader"
                payload = {
                    "raw": raw_b64,
                    "labelIds": ["INBOX", "UNREAD", "IMPORTANT"],
                }
                async with httpx.AsyncClient(timeout=6.0) as client:
                    token = await get_gmail_access_token(client, False)
                    if not token:
                        return
                    resp = await client.post(
                        import_url,
                        json=payload,
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if resp.status_code == 401:
                        token = await get_gmail_access_token(client, True)
                        if token:
                            await client.post(
                                import_url,
                                json=payload,
                                headers={"Authorization": f"Bearer {token}"},
                            )
            except Exception as exc:
                logger.warning("Gmail booking import failed: %s", type(exc).__name__)

        async def _fanout() -> None:
            ntfy_url, discord_webhook = load_fanout_endpoints()
            if ntfy_url:
                try:
                    async with httpx.AsyncClient(timeout=3.0) as client:
                        await client.post(
                            ntfy_url,
                            content=body_text.encode("utf-8"),
                            headers={
                                "Title": subject[:120],
                                "Content-Type": "text/plain; charset=utf-8",
                            },
                        )
                except Exception:
                    pass
            if discord_webhook:
                try:
                    async with httpx.AsyncClient(timeout=3.0) as client:
                        await client.post(
                            discord_webhook,
                            json={"content": f"**{subject}**\n{body_text[:1800]}"},
                        )
                except Exception:
                    pass

        await asyncio.gather(_pushover(), _gmail_import(), _fanout(), return_exceptions=True)

    @router.get("/slots")
    async def get_booking_slots(
        exclude_token: Optional[str] = Query(default=None, max_length=128),
    ):
        """Returns open 30-min consultation slots over the next 14 days from live Google Calendar freeBusy."""
        cfg = load_booking_config(config_path)
        base_meta = {
            "duration_min": int(cfg["duration_min"]),
            "host_timezone": cfg["host_timezone"],
            "min_notice_hours": int(cfg["min_notice_hours"]),
            "horizon_days": int(cfg["horizon_days"]),
            "buffer_min": int(cfg["buffer_min"]),
        }

        if not gcal.is_configured():
            return {
                "configured": False,
                "available": False,
                **base_meta,
                "days": [],
            }

        exclude_booking: Optional[Dict[str, Any]] = None
        if exclude_token and _TOKEN_RE.match(exclude_token.strip()):
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT id, start_iso, end_iso FROM bookings WHERE manage_token = ? AND status = 'confirmed'",
                    (exclude_token.strip(),),
                ).fetchone()
                if row:
                    exclude_booking = dict(row)

        try:
            days = await _fetch_live_days(
                cfg=cfg,
                use_cache=(exclude_booking is None),
                exclude_booking=exclude_booking,
            )
            return {
                "configured": True,
                "available": True,
                **base_meta,
                "days": days,
            }
        except Exception as exc:
            logger.warning("Failed fetching live booking slots: %s", type(exc).__name__)
            return {
                "configured": True,
                "available": False,
                **base_meta,
                "days": [],
            }

    @router.post("/book")
    async def create_booking(req: BookingCreateRequest, request: Request):
        """Books a confirmed 30-min Google Meet consult after live slot re-validation."""
        # 1. Honeypot check
        if req.website_url and req.website_url.strip():
            return {
                "ok": True,
                "booking": {
                    "status": "confirmed",
                    "start_iso": req.start_iso,
                    "end_iso": req.start_iso,
                    "duration_min": 30,
                    "meet_url": "",
                    "manage_url": "",
                },
            }

        # 2. Rate limiting
        ip = _client_ip(request)
        if not _allow_rate(book_rate_limits, ip, max_reqs=5, window_sec=600.0):
            raise HTTPException(
                status_code=429,
                detail="Too many booking attempts from this network. Please wait a few minutes or send an email.",
            )

        if not gcal.is_configured():
            raise HTTPException(
                status_code=503,
                detail="Calendar booking is temporarily offline. Please switch to the Send a Message tab.",
            )

        cfg = load_booking_config(config_path)
        duration_min = int(cfg["duration_min"])
        host_tz_name = cfg["host_timezone"]
        site_url = str(cfg["site_url"]).rstrip("/")

        clean_name = _clean_text(req.name, 200)
        clean_email = _clean_text(req.email, 254)
        tier_label = _clean_text(req.service_tier, 120) or "Business AI Consulting"
        clean_notes = (req.notes or "").strip()[:1500]
        utm_source = _clean_text(req.utm_source, 120)
        utm_medium = _clean_text(req.utm_medium, 120)
        utm_campaign = _clean_text(req.utm_campaign, 160)
        referrer = _clean_text(req.referrer, 300)
        landing_page = _clean_text(req.landing_page, 240)

        async with mutation_lock:
            try:
                live_days = await _fetch_live_days(cfg=cfg, use_cache=False)
            except Exception as exc:
                logger.warning("Calendar availability re-check failed: %s", type(exc).__name__)
                raise HTTPException(
                    status_code=503,
                    detail="Could not verify live calendar availability. Please try again or send a message.",
                )

            valid_slots = {
                s["start"]: s["end"]
                for day in live_days
                for s in day["slots"]
            }
            if req.start_iso not in valid_slots:
                raise HTTPException(
                    status_code=409,
                    detail="That time slot is no longer available. Please pick another open slot.",
                )

            end_iso = valid_slots[req.start_iso]
            start_dt_utc = _parse_iso_utc(req.start_iso)
            manage_token = secrets.token_urlsafe(32)
            manage_url = f"{site_url}/booking/manage/?token={manage_token}"

            description = _build_event_description(
                host_name=str(cfg["host_name"]),
                duration_min=duration_min,
                name=clean_name,
                email=clean_email,
                service_tier=tier_label,
                notes=clean_notes,
                start_dt_utc=start_dt_utc,
                visitor_tz=req.visitor_tz or "",
                host_tz=host_tz_name,
                manage_url=manage_url,
            )

            try:
                event_id, meet_url = await gcal.create_event(
                    calendar_id=cfg["primary_calendar_id"],
                    summary=f"Intro Consult: {clean_name} — {tier_label}",
                    description=description,
                    start_iso=req.start_iso,
                    end_iso=end_iso,
                    host_tz=host_tz_name,
                    attendee_email=clean_email,
                    attendee_name=clean_name,
                    request_id=f"eb-{manage_token[:28]}",
                )
            except Exception as exc:
                logger.warning("Google Calendar event creation failed: %s", type(exc).__name__)
                raise HTTPException(
                    status_code=502,
                    detail="Could not create the Google Calendar invite right now. Please try again or use the message tab.",
                )

            now_ts = time.time()
            clean_phone = normalize_phone_e164(req.phone)
            sms_opted_in = bool(req.sms_opt_in and clean_phone)
            sms_opt_in_at = now_ts if sms_opted_in else None
            with sqlite3.connect(db_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                cur = conn.execute(
                    """
                    INSERT INTO bookings (
                        created_at, updated_at, manage_token, status,
                        google_event_id, meet_url, start_iso, end_iso, duration_min,
                        visitor_tz, name, email, service_tier, notes,
                        utm_source, utm_medium, utm_campaign, referrer, landing_page,
                        phone, sms_opt_in, sms_opt_in_at
                    ) VALUES (?, ?, ?, 'confirmed', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_ts,
                        now_ts,
                        manage_token,
                        event_id,
                        meet_url,
                        req.start_iso,
                        end_iso,
                        duration_min,
                        req.visitor_tz or "",
                        clean_name,
                        clean_email,
                        tier_label,
                        clean_notes,
                        utm_source,
                        utm_medium,
                        utm_campaign,
                        referrer,
                        landing_page,
                        clean_phone,
                        1 if sms_opted_in else 0,
                        sms_opt_in_at,
                    ),
                )
                booking_id = int(cur.lastrowid or 0)
                schedule_reminders_for_booking(
                    conn,
                    booking_id=booking_id,
                    start_dt_utc=start_dt_utc,
                    now_ts=now_ts,
                    cfg=cfg,
                    sms_opt_in=sms_opted_in,
                    phone=clean_phone,
                )

            gcal.invalidate_cache()

        await _notify_booking_event(
            event_kind="booked",
            booking_id=booking_id,
            created_ts=now_ts,
            name=clean_name,
            email=clean_email,
            service_tier=tier_label,
            start_dt_utc=start_dt_utc,
            visitor_tz=req.visitor_tz or "",
            host_tz=host_tz_name,
            meet_url=meet_url,
            manage_url=manage_url,
            notes=clean_notes,
            utm_source=utm_source,
            utm_medium=utm_medium,
            utm_campaign=utm_campaign,
            referrer=referrer,
            landing_page=landing_page,
        )

        return {
            "ok": True,
            "booking": {
                "status": "confirmed",
                "start_iso": req.start_iso,
                "end_iso": end_iso,
                "duration_min": duration_min,
                "host_timezone": host_tz_name,
                "name": clean_name,
                "email": clean_email,
                "service_tier": tier_label,
                "notes": clean_notes,
                "meet_url": meet_url,
                "manage_url": manage_url,
            },
        }

    @router.get("/manage/{token}")
    async def get_booking_by_token(token: str, request: Request):
        """Fetches booking summary for the 1-click self-serve cancel/reschedule page."""
        ip = _client_ip(request)
        if not _allow_rate(manage_rate_limits, ip, max_reqs=30, window_sec=600.0):
            raise HTTPException(status_code=429, detail="Too many requests. Please try again shortly.")

        clean_tok = token.strip()
        if not _TOKEN_RE.match(clean_tok):
            raise HTTPException(status_code=404, detail="Booking link not found.")

        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """
                SELECT status, start_iso, end_iso, duration_min, visitor_tz,
                       name, email, service_tier, notes, meet_url
                FROM bookings
                WHERE manage_token = ?
                """,
                (clean_tok,),
            ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Booking link not found.")

        cfg = load_booking_config(config_path)
        start_dt = _parse_iso_utc(row["start_iso"])
        now_utc = datetime.now(timezone.utc)
        can_modify = row["status"] == "confirmed" and start_dt > now_utc

        return {
            "ok": True,
            "booking": {
                "status": row["status"],
                "start_iso": row["start_iso"],
                "end_iso": row["end_iso"],
                "duration_min": int(row["duration_min"]),
                "host_timezone": cfg["host_timezone"],
                "visitor_tz": row["visitor_tz"],
                "name": row["name"],
                "email": row["email"],
                "service_tier": row["service_tier"],
                "notes": row["notes"],
                "meet_url": row["meet_url"],
                "can_modify": can_modify,
                "is_past": start_dt <= now_utc,
            },
        }

    @router.post("/reschedule")
    async def reschedule_booking(req: BookingRescheduleRequest, request: Request):
        """Self-serve reschedule: validates new slot, patches Google Calendar event, notifies Eli."""
        ip = _client_ip(request)
        if not _allow_rate(manage_rate_limits, ip, max_reqs=15, window_sec=600.0):
            raise HTTPException(status_code=429, detail="Too many requests. Please try again shortly.")

        if not gcal.is_configured():
            raise HTTPException(status_code=503, detail="Calendar service is temporarily offline.")

        cfg = load_booking_config(config_path)
        host_tz_name = cfg["host_timezone"]
        site_url = str(cfg["site_url"]).rstrip("/")

        async with mutation_lock:
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT * FROM bookings WHERE manage_token = ?", (req.token,)
                ).fetchone()

            if not row:
                raise HTTPException(status_code=404, detail="Booking not found.")
            if row["status"] != "confirmed":
                raise HTTPException(status_code=400, detail="Cancelled bookings cannot be rescheduled.")

            old_start_dt = _parse_iso_utc(row["start_iso"])
            if old_start_dt <= datetime.now(timezone.utc):
                raise HTTPException(status_code=400, detail="Past meetings cannot be rescheduled.")
            if req.new_start_iso == row["start_iso"]:
                raise HTTPException(
                    status_code=400, detail="Please choose a different time than your current booking."
                )

            booking_dict = dict(row)
            live_days = await _fetch_live_days(
                cfg=cfg, use_cache=False, exclude_booking=booking_dict
            )
            valid_slots = {
                s["start"]: s["end"]
                for day in live_days
                for s in day["slots"]
            }
            if req.new_start_iso not in valid_slots:
                raise HTTPException(
                    status_code=409,
                    detail="That new time slot is no longer available. Please choose another slot.",
                )

            new_end_iso = valid_slots[req.new_start_iso]
            new_start_dt = _parse_iso_utc(req.new_start_iso)
            effective_tz = req.visitor_tz or row["visitor_tz"] or ""
            manage_url = f"{site_url}/booking/manage/?token={req.token}"

            description = _build_event_description(
                host_name=str(cfg["host_name"]),
                duration_min=int(row["duration_min"]),
                name=row["name"],
                email=row["email"],
                service_tier=row["service_tier"],
                notes=row["notes"],
                start_dt_utc=new_start_dt,
                visitor_tz=effective_tz,
                host_tz=host_tz_name,
                manage_url=manage_url,
            )

            meet_url = row["meet_url"]
            if row["google_event_id"]:
                try:
                    patched_meet = await gcal.patch_event(
                        calendar_id=cfg["primary_calendar_id"],
                        event_id=row["google_event_id"],
                        start_iso=req.new_start_iso,
                        end_iso=new_end_iso,
                        host_tz=host_tz_name,
                        description=description,
                    )
                    if patched_meet:
                        meet_url = patched_meet
                except Exception as exc:
                    logger.warning("Google Calendar patch_event failed: %s", type(exc).__name__)
                    raise HTTPException(
                        status_code=502,
                        detail="Could not update the Google Calendar event right now. Please try again.",
                    )

            now_ts = time.time()
            with sqlite3.connect(db_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute(
                    """
                    UPDATE bookings
                    SET start_iso = ?, end_iso = ?, updated_at = ?, visitor_tz = ?, meet_url = ?
                    WHERE id = ?
                    """,
                    (req.new_start_iso, new_end_iso, now_ts, effective_tz, meet_url, row["id"]),
                )
                schedule_reminders_for_booking(
                    conn,
                    booking_id=int(row["id"]),
                    start_dt_utc=new_start_dt,
                    now_ts=now_ts,
                    cfg=cfg,
                    sms_opt_in=bool(row["sms_opt_in"]) if "sms_opt_in" in row.keys() else False,
                    phone=str(row["phone"] or "") if "phone" in row.keys() else "",
                )

            gcal.invalidate_cache()

        old_time_str = _format_human_time(old_start_dt, host_tz_name)
        await _notify_booking_event(
            event_kind="rescheduled",
            booking_id=int(row["id"]),
            created_ts=now_ts,
            name=row["name"],
            email=row["email"],
            service_tier=row["service_tier"],
            start_dt_utc=new_start_dt,
            visitor_tz=effective_tz,
            host_tz=host_tz_name,
            meet_url=meet_url,
            manage_url=manage_url,
            notes=row["notes"],
            extra_note=f"Previous time: {old_time_str}",
        )

        return {
            "ok": True,
            "booking": {
                "status": "confirmed",
                "start_iso": req.new_start_iso,
                "end_iso": new_end_iso,
                "duration_min": int(row["duration_min"]),
                "host_timezone": host_tz_name,
                "visitor_tz": effective_tz,
                "name": row["name"],
                "email": row["email"],
                "service_tier": row["service_tier"],
                "notes": row["notes"],
                "meet_url": meet_url,
                "can_modify": True,
                "is_past": False,
            },
        }

    @router.post("/cancel")
    async def cancel_booking(req: BookingCancelRequest, request: Request):
        """Self-serve cancellation: deletes Google Calendar event, marks cancelled, notifies Eli."""
        ip = _client_ip(request)
        if not _allow_rate(manage_rate_limits, ip, max_reqs=15, window_sec=600.0):
            raise HTTPException(status_code=429, detail="Too many requests. Please try again shortly.")

        cfg = load_booking_config(config_path)
        host_tz_name = cfg["host_timezone"]
        site_url = str(cfg["site_url"]).rstrip("/")

        async with mutation_lock:
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT * FROM bookings WHERE manage_token = ?", (req.token,)
                ).fetchone()

            if not row:
                raise HTTPException(status_code=404, detail="Booking not found.")
            if row["status"] == "cancelled":
                return {"ok": True, "status": "cancelled"}

            start_dt = _parse_iso_utc(row["start_iso"])
            if start_dt <= datetime.now(timezone.utc):
                raise HTTPException(status_code=400, detail="Past meetings cannot be cancelled.")

            if row["google_event_id"] and gcal.is_configured():
                try:
                    await gcal.delete_event(
                        calendar_id=cfg["primary_calendar_id"],
                        event_id=row["google_event_id"],
                    )
                except Exception as exc:
                    logger.warning("Google Calendar delete_event failed: %s", type(exc).__name__)
                    raise HTTPException(
                        status_code=502,
                        detail="Could not cancel the Google Calendar invite right now. Please try again.",
                    )

            now_ts = time.time()
            with sqlite3.connect(db_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute(
                    "UPDATE bookings SET status = 'cancelled', updated_at = ? WHERE id = ?",
                    (now_ts, row["id"]),
                )
                cancel_reminders_for_booking(
                    conn,
                    booking_id=int(row["id"]),
                    now_ts=now_ts,
                )

            gcal.invalidate_cache()

        reason_line = f"Cancellation reason: {req.reason}" if req.reason else ""
        await _notify_booking_event(
            event_kind="cancelled",
            booking_id=int(row["id"]),
            created_ts=now_ts,
            name=row["name"],
            email=row["email"],
            service_tier=row["service_tier"],
            start_dt_utc=start_dt,
            visitor_tz=row["visitor_tz"] or "",
            host_tz=host_tz_name,
            meet_url=row["meet_url"] or "",
            manage_url=f"{site_url}/booking/manage/?token={req.token}",
            notes=row["notes"] or "",
            extra_note=reason_line,
        )

        return {"ok": True, "status": "cancelled"}

    return router

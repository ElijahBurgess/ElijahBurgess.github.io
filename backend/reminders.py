"""
Booking Reminder Engine for eliburgessconsulting.com
Mounted into FastAPI lifespan on CT 104 (/opt/apps/website-api).

Design:
- SQLite-backed `booking_reminders` queue (idempotent per booking_id + channel + offset + scheduled_for)
- Sends 24-hour and 1-hour reminder emails via Gmail REST API (`users.messages.send`)
  using the existing burgessmeditation@gmail.com OAuth token, sending as elib@eliburgessconsulting.com
- Clean channel dispatcher ready for future optional SMS providers (Twilio / Telnyx)
  with opt-in phone storage already supported in the `bookings` table.
"""

import asyncio
import base64
import html
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, format_datetime, make_msgid
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

logger = logging.getLogger("website-api.reminders")

DEFAULT_REMINDER_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "poll_interval_sec": 60,
    "email_offsets_min": [1440, 60],  # 24 hours & 1 hour before meeting
    "sms_offsets_min": [],            # Future: e.g. [60] when an SMS provider is attached
    "min_lead_time_margin_min": 30,   # Skip reminder if scheduled_for <= now + 30m at booking time
    "stale_grace_min": 45,            # Skip if overdue by >45m (e.g. prolonged outage)
    "max_attempts": 3,
}

_PHONE_CLEAN_RE = re.compile(r"[^\d+]")
_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")


def normalize_phone_e164(raw: Optional[str]) -> str:
    """Normalizes US 10-digit or E.164 phone numbers; returns empty string if blank/invalid."""
    if not raw:
        return ""
    cleaned = _PHONE_CLEAN_RE.sub("", str(raw).strip())
    if not cleaned:
        return ""
    if not cleaned.startswith("+"):
        if len(cleaned) == 10:
            cleaned = "+1" + cleaned
        elif len(cleaned) == 11 and cleaned.startswith("1"):
            cleaned = "+" + cleaned
        else:
            return ""
    return cleaned if _E164_RE.match(cleaned) else ""


def get_reminder_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Merges DEFAULT_REMINDER_CONFIG with any overrides in cfg['reminders']."""
    merged = dict(DEFAULT_REMINDER_CONFIG)
    raw = cfg.get("reminders")
    if isinstance(raw, dict):
        merged.update(raw)
    return merged


def _parse_iso_utc(iso_str: str) -> datetime:
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_human_time(dt_utc: datetime, tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, Exception):
        tz = ZoneInfo("America/Chicago")
    local = dt_utc.astimezone(tz)
    return local.strftime("%a, %b %-d, %Y at %-I:%M %p %Z")


def _format_offset_label(offset_minutes: int) -> str:
    if offset_minutes >= 1440 and offset_minutes % 1440 == 0:
        days = offset_minutes // 1440
        return "24 hours" if days == 1 else f"{days} days"
    if offset_minutes >= 60 and offset_minutes % 60 == 0:
        hours = offset_minutes // 60
        return "1 hour" if hours == 1 else f"{hours} hours"
    return f"{offset_minutes} minutes"


def init_reminders_db(db_path: Path) -> None:
    """
    Creates the `booking_reminders` table & indexes and runs idempotent migrations
    adding optional SMS opt-in columns (`phone`, `sms_opt_in`, `sms_opt_in_at`) to `bookings`.
    """
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")

            # Add future-ready SMS columns onto existing bookings table if present
            booking_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(bookings)").fetchall()
            }
            if booking_cols:
                if "phone" not in booking_cols:
                    conn.execute("ALTER TABLE bookings ADD COLUMN phone TEXT DEFAULT ''")
                if "sms_opt_in" not in booking_cols:
                    conn.execute("ALTER TABLE bookings ADD COLUMN sms_opt_in INTEGER NOT NULL DEFAULT 0")
                if "sms_opt_in_at" not in booking_cols:
                    conn.execute("ALTER TABLE bookings ADD COLUMN sms_opt_in_at REAL")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS booking_reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    booking_id INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    offset_minutes INTEGER NOT NULL,
                    scheduled_for_ts REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    sent_at REAL,
                    provider_msg_id TEXT DEFAULT '',
                    last_error TEXT DEFAULT '',
                    UNIQUE(booking_id, channel, offset_minutes, scheduled_for_ts)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_booking_reminders_due "
                "ON booking_reminders(status, scheduled_for_ts)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_booking_reminders_booking "
                "ON booking_reminders(booking_id, status)"
            )
    except Exception as exc:
        logger.warning("init_reminders_db skipped: %s", type(exc).__name__)


def schedule_reminders_for_booking(
    conn: sqlite3.Connection,
    *,
    booking_id: int,
    start_dt_utc: datetime,
    now_ts: float,
    cfg: Dict[str, Any],
    sms_opt_in: bool = False,
    phone: str = "",
    cancel_existing_pending: bool = True,
) -> int:
    """
    Schedules reminder rows inside an open SQLite transaction for a booking.
    - Cancels any prior pending rows for the booking (safe for reschedules).
    - Marks offsets whose scheduled_for_ts <= now + min_lead_time_margin as 'skipped'
      so short-notice bookings never fire a stale "24h reminder" immediately.
    Returns count of newly inserted 'pending' rows.
    """
    rcfg = get_reminder_config(cfg)
    if cancel_existing_pending:
        conn.execute(
            """
            UPDATE booking_reminders
            SET status = 'cancelled', updated_at = ?
            WHERE booking_id = ? AND status = 'pending'
            """,
            (now_ts, booking_id),
        )

    if not rcfg.get("enabled", True):
        return 0

    start_ts = start_dt_utc.astimezone(timezone.utc).timestamp()
    margin_sec = max(0, int(rcfg.get("min_lead_time_margin_min", 30))) * 60

    plan: List[Tuple[str, int]] = []
    for raw_off in rcfg.get("email_offsets_min") or []:
        off = int(raw_off)
        if off > 0:
            plan.append(("email", off))

    clean_phone = normalize_phone_e164(phone)
    if sms_opt_in and clean_phone:
        for raw_off in rcfg.get("sms_offsets_min") or []:
            off = int(raw_off)
            if off > 0:
                plan.append(("sms", off))

    pending_inserted = 0
    for channel, offset_min in plan:
        scheduled_for_ts = round(start_ts - (offset_min * 60), 3)
        if scheduled_for_ts <= now_ts + margin_sec:
            status = "skipped"
            last_error = "booked_inside_lead_window"
        else:
            status = "pending"
            last_error = ""

        cur = conn.execute(
            """
            INSERT OR IGNORE INTO booking_reminders (
                booking_id, channel, offset_minutes, scheduled_for_ts,
                status, attempts, created_at, updated_at, last_error
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                booking_id,
                channel,
                offset_min,
                scheduled_for_ts,
                status,
                now_ts,
                now_ts,
                last_error,
            ),
        )
        if status == "pending" and cur.rowcount > 0:
            pending_inserted += 1

    return pending_inserted


def cancel_reminders_for_booking(
    conn: sqlite3.Connection,
    *,
    booking_id: int,
    now_ts: float,
) -> int:
    """Cancels all pending reminders for a booking inside an open SQLite transaction."""
    cur = conn.execute(
        """
        UPDATE booking_reminders
        SET status = 'cancelled', updated_at = ?
        WHERE booking_id = ? AND status = 'pending'
        """,
        (now_ts, booking_id),
    )
    return int(cur.rowcount or 0)


def backfill_missing_reminders(
    db_path: Path,
    cfg: Dict[str, Any],
    *,
    now_ts: Optional[float] = None,
) -> int:
    """
    Idempotently schedules reminders for any existing future confirmed bookings
    that do not yet have any rows in `booking_reminders`.
    """
    if not db_path.is_file():
        return 0
    rcfg = get_reminder_config(cfg)
    if not rcfg.get("enabled", True):
        return 0

    ts_now = now_ts if now_ts is not None else time.time()
    created_total = 0
    try:
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            rows = conn.execute(
                """
                SELECT b.id, b.start_iso, b.phone, b.sms_opt_in
                FROM bookings b
                WHERE b.status = 'confirmed'
                  AND NOT EXISTS (
                      SELECT 1 FROM booking_reminders r WHERE r.booking_id = b.id
                  )
                """
            ).fetchall()
            for r in rows:
                try:
                    start_dt = _parse_iso_utc(r["start_iso"])
                except Exception:
                    continue
                if start_dt.timestamp() <= ts_now:
                    continue
                created_total += schedule_reminders_for_booking(
                    conn,
                    booking_id=int(r["id"]),
                    start_dt_utc=start_dt,
                    now_ts=ts_now,
                    cfg=cfg,
                    sms_opt_in=bool(r["sms_opt_in"]),
                    phone=str(r["phone"] or ""),
                    cancel_existing_pending=False,
                )
    except Exception as exc:
        logger.warning("backfill_missing_reminders failed: %s", type(exc).__name__)
    return created_total


def build_reminder_email_message(
    *,
    booking: Dict[str, Any],
    offset_minutes: int,
    cfg: Dict[str, Any],
    now_ts: Optional[float] = None,
) -> EmailMessage:
    """Builds a clean multipart (plain text + HTML) reminder email for the visitor."""
    host_name = str(cfg.get("host_name") or "Eli Burgess")
    from_email = str(cfg.get("from_email") or "elib@eliburgessconsulting.com").strip()
    host_tz = str(cfg.get("host_timezone") or "America/Chicago")
    site_url = str(cfg.get("site_url") or "https://www.eliburgessconsulting.com").rstrip("/")

    visitor_name = str(booking.get("name") or "").strip() or "there"
    first_name = visitor_name.split()[0]
    visitor_email = str(booking.get("email") or "").strip()
    service_tier = str(booking.get("service_tier") or "Intro Consult").strip()
    duration_min = int(booking.get("duration_min") or cfg.get("duration_min") or 30)
    visitor_tz = str(booking.get("visitor_tz") or "").strip()
    meet_url = str(booking.get("meet_url") or "").strip()
    manage_token = str(booking.get("manage_token") or "").strip()
    manage_url = f"{site_url}/booking/manage/?token={manage_token}" if manage_token else site_url

    start_dt_utc = _parse_iso_utc(str(booking["start_iso"]))
    primary_tz = visitor_tz if visitor_tz else host_tz
    primary_time = _format_human_time(start_dt_utc, primary_tz)
    central_time = _format_human_time(start_dt_utc, host_tz)
    show_central_line = primary_tz != host_tz

    offset_label = _format_offset_label(offset_minutes)
    if offset_minutes >= 720:
        subject = f"Reminder: {duration_min}-Min Call Tomorrow with {host_name} ({primary_time})"
        lead_sentence = f"Quick reminder that our {duration_min}-minute call is coming up tomorrow."
    elif offset_minutes <= 120:
        subject = f"Starting in {offset_label}: {duration_min}-Min Call with {host_name}"
        lead_sentence = f"Quick reminder that our {duration_min}-minute call starts in {offset_label}."
    else:
        subject = f"Reminder ({offset_label}): {duration_min}-Min Call with {host_name}"
        lead_sentence = f"Quick reminder that our {duration_min}-minute call starts in {offset_label}."

    # Plain-text body
    text_lines = [
        f"Hi {first_name},",
        "",
        lead_sentence,
        "",
        f"Topic: {service_tier}",
        f"Time:  {primary_time}",
    ]
    if show_central_line:
        text_lines.append(f"Central Time: {central_time}")
    if meet_url:
        text_lines.extend(["", f"Join Google Meet: {meet_url}"])
    text_lines.extend(
        [
            "",
            f"Need to reschedule or cancel? {manage_url}",
            "",
            "Feel free to reply directly to this email if anything comes up.",
            "",
            f"Best,",
            host_name,
            "Eli Burgess Consulting",
            site_url,
        ]
    )
    plain_body = "\n".join(text_lines)

    # Clean HTML body
    esc_first = html.escape(first_name)
    esc_lead = html.escape(lead_sentence)
    esc_tier = html.escape(service_tier)
    esc_primary_time = html.escape(primary_time)
    esc_central_time = html.escape(central_time)
    esc_host = html.escape(host_name)
    esc_site = html.escape(site_url)

    central_row = (
        f"<tr><td style='padding:4px 0;color:#64748b;font-size:13px;'>Central Time</td>"
        f"<td style='padding:4px 0 4px 14px;color:#334155;font-size:13px;'>{esc_central_time}</td></tr>"
        if show_central_line
        else ""
    )
    meet_block = ""
    if meet_url:
        esc_meet = html.escape(meet_url, quote=True)
        meet_block = (
            f"<p style='margin:22px 0;'>"
            f"<a href='{esc_meet}' style='display:inline-block;background:#b45309;color:#ffffff;"
            f"text-decoration:none;font-weight:600;padding:11px 20px;border-radius:6px;font-size:15px;'>"
            f"Join Google Meet &rarr;</a></p>"
            f"<p style='margin:0 0 16px;font-size:13px;color:#64748b;'>Direct link: "
            f"<a href='{esc_meet}' style='color:#0369a1;'>{esc_meet}</a></p>"
        )

    esc_manage = html.escape(manage_url, quote=True)
    html_body = f"""<!doctype html>
<html>
  <body style="margin:0;padding:24px;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#0f172a;line-height:1.55;">
    <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:28px 30px;">
      <p style="margin:0 0 14px;font-size:15px;">Hi {esc_first},</p>
      <p style="margin:0 0 18px;font-size:15px;">{esc_lead}</p>
      <table style="border-collapse:collapse;width:100%;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:12px 16px;margin:0 0 18px;">
        <tr>
          <td style="padding:6px 0 6px 14px;color:#64748b;font-size:14px;width:105px;">Topic</td>
          <td style="padding:6px 14px;color:#0f172a;font-size:14px;font-weight:600;">{esc_tier}</td>
        </tr>
        <tr>
          <td style="padding:6px 0 6px 14px;color:#64748b;font-size:14px;">When</td>
          <td style="padding:6px 14px;color:#0f172a;font-size:14px;font-weight:600;">{esc_primary_time}</td>
        </tr>
        {central_row}
      </table>
      {meet_block}
      <p style="margin:18px 0 8px;font-size:14px;color:#475569;">
        Need to reschedule or cancel?
        <a href="{esc_manage}" style="color:#0369a1;font-weight:600;">Manage your booking</a>.
      </p>
      <p style="margin:0 0 18px;font-size:14px;color:#475569;">
        Feel free to reply directly to this email if anything comes up.
      </p>
      <p style="margin:0;font-size:14px;color:#0f172a;">
        Best,<br>
        <strong>{esc_host}</strong><br>
        <a href="{esc_site}" style="color:#64748b;text-decoration:none;font-size:13px;">Eli Burgess Consulting</a>
      </p>
    </div>
  </body>
</html>"""

    ts = now_ts if now_ts is not None else time.time()
    dt_now = datetime.fromtimestamp(ts, tz=ZoneInfo(host_tz))

    msg = EmailMessage()
    msg["From"] = formataddr((host_name, from_email))
    msg["To"] = formataddr((visitor_name, visitor_email))
    msg["Reply-To"] = formataddr((host_name, from_email))
    msg["Subject"] = subject
    msg["Date"] = format_datetime(dt_now)
    msg["Message-ID"] = make_msgid(
        idstring=f"reminder-{booking.get('id', 0)}-{offset_minutes}-{int(ts)}",
        domain="eliburgessconsulting.com",
    )
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    return msg


def build_reminder_sms_body(
    *,
    booking: Dict[str, Any],
    offset_minutes: int,
    cfg: Dict[str, Any],
) -> str:
    """Builds a concise SMS reminder body for future SMS provider integration."""
    host_name = str(cfg.get("host_name") or "Eli Burgess")
    host_tz = str(cfg.get("host_timezone") or "America/Chicago")
    visitor_tz = str(booking.get("visitor_tz") or "").strip() or host_tz
    start_dt_utc = _parse_iso_utc(str(booking["start_iso"]))
    time_str = _format_human_time(start_dt_utc, visitor_tz)
    meet_url = str(booking.get("meet_url") or "").strip()
    offset_label = _format_offset_label(offset_minutes)

    parts = [f"Reminder: Your call with {host_name} starts in {offset_label} ({time_str})."]
    if meet_url:
        parts.append(f"Join: {meet_url}")
    parts.append("Reply STOP to opt out.")
    return " ".join(parts)


class ReminderEmailSender(Protocol):
    async def send_email(self, msg: EmailMessage) -> str:
        ...


class ReminderSmsSender(Protocol):
    async def send_sms(self, *, to_phone: str, body: str) -> str:
        ...


class GmailApiEmailSender:
    """
    Sends outbound reminder emails via Gmail REST API `users.messages.send`
    using the burgessmeditation@gmail.com OAuth token (requires gmail.modify or gmail.send).
    """

    def __init__(
        self,
        get_gmail_access_token: Callable[[httpx.AsyncClient, bool], Awaitable[Optional[str]]],
    ):
        self._get_token = get_gmail_access_token

    async def send_email(self, msg: EmailMessage) -> str:
        raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
        payload = {"raw": raw_b64}

        async with httpx.AsyncClient(timeout=10.0) as client:
            token = await self._get_token(client, False)
            if not token:
                raise RuntimeError("Gmail OAuth token is not configured.")
            resp = await client.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                token = await self._get_token(client, True)
                if token:
                    resp = await client.post(
                        url,
                        json=payload,
                        headers={"Authorization": f"Bearer {token}"},
                    )
            if resp.status_code >= 400:
                raise RuntimeError(f"Gmail messages.send returned HTTP {resp.status_code}")
            data = resp.json()
            return str(data.get("id") or "")


class BookingReminderWorker:
    """
    Polls SQLite for due booking reminders and dispatches them via configured channel senders.
    Safe across restarts: recovers stuck 'sending' rows, guards against stale outages,
    retries transient errors with backoff, and alerts Eli via Pushover on permanent failure.
    """

    def __init__(
        self,
        *,
        db_path: Path,
        load_config: Callable[[], Dict[str, Any]],
        email_sender: ReminderEmailSender,
        sms_sender: Optional[ReminderSmsSender] = None,
        load_pushover_creds: Optional[Callable[[], Tuple[Optional[str], Optional[str]]]] = None,
    ):
        self.db_path = db_path
        self.load_config = load_config
        self.email_sender = email_sender
        self.sms_sender = sms_sender
        self.load_pushover_creds = load_pushover_creds

    async def _alert_failure(self, booking: Dict[str, Any], channel: str, offset_min: int, err: str) -> None:
        if not self.load_pushover_creds:
            return
        user_key, api_token = self.load_pushover_creds()
        if not (user_key and api_token):
            return
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                await client.post(
                    "https://api.pushover.net/1/messages.json",
                    data={
                        "token": api_token,
                        "user": user_key,
                        "title": f"Booking Reminder Failed ({channel}, {offset_min}m)",
                        "message": (
                            f"Booking #{booking.get('id')} ({booking.get('name')} <{booking.get('email')}>)\n"
                            f"Start: {booking.get('start_iso')}\n"
                            f"Error: {err[:300]}"
                        )[:950],
                    },
                )
        except Exception:
            pass

    async def process_due_reminders(self, *, now_ts: Optional[float] = None) -> Dict[str, int]:
        """Processes all currently due reminders once. Returns summary counts."""
        stats = {"sent": 0, "skipped": 0, "cancelled": 0, "retried": 0, "failed": 0}
        if not self.db_path.is_file():
            return stats

        cfg = self.load_config()
        rcfg = get_reminder_config(cfg)
        if not rcfg.get("enabled", True):
            return stats

        ts_now = now_ts if now_ts is not None else time.time()
        max_attempts = max(1, int(rcfg.get("max_attempts", 3)))
        stale_grace_sec = max(5, int(rcfg.get("stale_grace_min", 45))) * 60

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")

            # Recover any row stuck in 'sending' for >5 min (e.g. crash mid-request)
            conn.execute(
                """
                UPDATE booking_reminders
                SET status = CASE WHEN attempts < ? THEN 'pending' ELSE 'failed' END,
                    last_error = CASE WHEN last_error = '' THEN 'recovered_after_restart' ELSE last_error END,
                    updated_at = ?
                WHERE status = 'sending' AND updated_at <= ?
                """,
                (max_attempts, ts_now, ts_now - 300.0),
            )

            due_rows = conn.execute(
                """
                SELECT r.id AS reminder_id, r.booking_id, r.channel, r.offset_minutes,
                       r.scheduled_for_ts, r.attempts,
                       b.id, b.status AS booking_status, b.manage_token, b.start_iso,
                       b.end_iso, b.duration_min, b.visitor_tz, b.name, b.email,
                       b.service_tier, b.meet_url, b.phone, b.sms_opt_in
                FROM booking_reminders r
                JOIN bookings b ON b.id = r.booking_id
                WHERE r.status = 'pending' AND r.scheduled_for_ts <= ?
                ORDER BY r.scheduled_for_ts ASC
                LIMIT 25
                """,
                (ts_now,),
            ).fetchall()

        for row in due_rows:
            rem_id = int(row["reminder_id"])
            channel = str(row["channel"])
            offset_min = int(row["offset_minutes"])
            sched_ts = float(row["scheduled_for_ts"])
            booking_dict = dict(row)

            # 1. Booking no longer confirmed -> cancel reminder
            if row["booking_status"] != "confirmed":
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute(
                        "UPDATE booking_reminders SET status = 'cancelled', updated_at = ? WHERE id = ? AND status = 'pending'",
                        (ts_now, rem_id),
                    )
                stats["cancelled"] += 1
                continue

            # 2. Meeting already started or overdue past grace window -> skip
            try:
                start_ts = _parse_iso_utc(str(row["start_iso"])).timestamp()
            except Exception:
                start_ts = 0.0

            if ts_now >= start_ts or (ts_now - sched_ts) > stale_grace_sec:
                reason = "meeting_already_started" if ts_now >= start_ts else "past_grace_window"
                with sqlite3.connect(self.db_path) as conn:
                    conn.execute(
                        "UPDATE booking_reminders SET status = 'skipped', last_error = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
                        (reason, ts_now, rem_id),
                    )
                stats["skipped"] += 1
                continue

            # 3. Atomic claim
            with sqlite3.connect(self.db_path) as conn:
                cur = conn.execute(
                    """
                    UPDATE booking_reminders
                    SET status = 'sending', attempts = attempts + 1, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (ts_now, rem_id),
                )
                if cur.rowcount != 1:
                    continue
                attempt_num = int(row["attempts"]) + 1

            # 4. Dispatch by channel
            try:
                if channel == "email":
                    msg = build_reminder_email_message(
                        booking=booking_dict,
                        offset_minutes=offset_min,
                        cfg=cfg,
                        now_ts=ts_now,
                    )
                    provider_id = await self.email_sender.send_email(msg)
                elif channel == "sms":
                    if self.sms_sender is None:
                        with sqlite3.connect(self.db_path) as conn:
                            conn.execute(
                                "UPDATE booking_reminders SET status = 'skipped', last_error = 'sms_provider_not_configured', updated_at = ? WHERE id = ?",
                                (ts_now, rem_id),
                            )
                        stats["skipped"] += 1
                        continue
                    phone = normalize_phone_e164(row["phone"])
                    if not (row["sms_opt_in"] and phone):
                        with sqlite3.connect(self.db_path) as conn:
                            conn.execute(
                                "UPDATE booking_reminders SET status = 'skipped', last_error = 'sms_not_opted_in', updated_at = ? WHERE id = ?",
                                (ts_now, rem_id),
                            )
                        stats["skipped"] += 1
                        continue
                    body = build_reminder_sms_body(
                        booking=booking_dict,
                        offset_minutes=offset_min,
                        cfg=cfg,
                    )
                    provider_id = await self.sms_sender.send_sms(to_phone=phone, body=body)
                else:
                    with sqlite3.connect(self.db_path) as conn:
                        conn.execute(
                            "UPDATE booking_reminders SET status = 'skipped', last_error = ?, updated_at = ? WHERE id = ?",
                            (f"unknown_channel:{channel}", ts_now, rem_id),
                        )
                    stats["skipped"] += 1
                    continue

                with sqlite3.connect(self.db_path) as conn:
                    conn.execute(
                        """
                        UPDATE booking_reminders
                        SET status = 'sent', sent_at = ?, provider_msg_id = ?, last_error = '', updated_at = ?
                        WHERE id = ?
                        """,
                        (ts_now, provider_id, ts_now, rem_id),
                    )
                stats["sent"] += 1

            except Exception as exc:
                err_text = f"{type(exc).__name__}: {str(exc)}"[:400]
                logger.warning("Reminder #%d (%s, %dm) failed on attempt %d: %s", rem_id, channel, offset_min, attempt_num, err_text)
                if attempt_num < max_attempts:
                    retry_at = ts_now + (120.0 * attempt_num)
                    with sqlite3.connect(self.db_path) as conn:
                        conn.execute(
                            """
                            UPDATE booking_reminders
                            SET status = 'pending', scheduled_for_ts = ?, last_error = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (retry_at, err_text, ts_now, rem_id),
                        )
                    stats["retried"] += 1
                else:
                    with sqlite3.connect(self.db_path) as conn:
                        conn.execute(
                            """
                            UPDATE booking_reminders
                            SET status = 'failed', last_error = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (err_text, ts_now, rem_id),
                        )
                    stats["failed"] += 1
                    await self._alert_failure(booking_dict, channel, offset_min, err_text)

        return stats

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Background polling loop driven by FastAPI lifespan."""
        logger.info("Booking reminder worker started.")
        while not stop_event.is_set():
            poll_sec = 60
            try:
                cfg = self.load_config()
                rcfg = get_reminder_config(cfg)
                poll_sec = max(15, int(rcfg.get("poll_interval_sec", 60)))
                await self.process_due_reminders()
            except Exception as exc:
                logger.warning("Booking reminder loop iteration error: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=poll_sec)
            except asyncio.TimeoutError:
                pass
        logger.info("Booking reminder worker stopped.")

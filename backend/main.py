"""
Proxmox Homelab API Backend for Personal AI Portfolio & Coaching Website
Deployed on CT 104 (192.168.0.108:8006) at /opt/apps/website-api/main.py
"""
import asyncio
import base64
import json
import logging
import os
import re
import sqlite3
import time
import urllib.parse
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, format_datetime, make_msgid
from pathlib import Path
from typing import Optional, List, Dict, Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, field_validator

from booking import create_booking_router, load_booking_config
from reminders import (
    BookingReminderWorker,
    GmailApiEmailSender,
    backfill_missing_reminders,
    get_reminder_config,
)

logger = logging.getLogger("website-api")


@asynccontextmanager
async def _app_lifespan(_app: FastAPI):
    stop_event = asyncio.Event()
    worker_task: Optional[asyncio.Task] = None
    if os.environ.get("BOOKING_DISABLE_REMINDER_WORKER") != "1":
        try:
            cfg = load_booking_config()
            backfill_missing_reminders(DB_PATH, cfg)
            worker = BookingReminderWorker(
                db_path=DB_PATH,
                load_config=load_booking_config,
                email_sender=GmailApiEmailSender(_get_gmail_access_token),
                load_pushover_creds=_load_pushover_creds,
            )
            worker_task = asyncio.create_task(worker.run_forever(stop_event))
        except Exception as exc:
            logger.warning("Booking reminder worker startup skipped: %s", type(exc).__name__)
    try:
        yield
    finally:
        stop_event.set()
        if worker_task is not None:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Eli Burgess Consulting — Portfolio & Booking API",
    version="1.3.0",
    lifespan=_app_lifespan,
)

# Hardened CORS policy: specific public origins + regex for local dev & tailscale
ALLOWED_ORIGINS = [
    "https://eliburgessconsulting.com",
    "https://www.eliburgessconsulting.com",
    "https://arena.eliburgessconsulting.com",
    "http://localhost:4321",
    "http://127.0.0.1:4321",
    "http://192.168.0.106:4321",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|100\.\d+\.\d+\.\d+)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_PATH = Path(os.environ.get("WEBSITE_DB_PATH", "/opt/apps/website-api/inquiries.db"))
DEAL_HUNTER_DB = Path(os.environ.get("DEAL_HUNTER_DB_PATH", "/opt/apps/deal-hunter-data/deal_hunter.db"))
GMAIL_TOKEN_PATH = Path(os.environ.get("GMAIL_TOKEN_FILE", "/opt/apps/website-api/gmail_token.json"))
CALENDAR_TOKEN_PATH = Path(os.environ.get("CALENDAR_TOKEN_FILE", "/opt/apps/website-api/calendar_token.json"))
WEBSITE_INBOX_ADDRESS = os.environ.get("WEBSITE_INBOX_ADDRESS", "elib@eliburgessconsulting.com")
INQUIRY_TZ = ZoneInfo("America/Chicago")
_EMAIL_RE = re.compile(r"^[^@\s\r\n<>]+@[^@\s\r\n<>]+\.[^@\s\r\n<>]+$")

_gmail_token_lock = asyncio.Lock()
_gmail_cached_access_token: Optional[str] = None
_gmail_cached_expires_at: float = 0.0

# Lightweight in-memory rate limiting: max 5 requests per 600s window per client IP
_inquiry_rate_limits: Dict[str, List[float]] = defaultdict(list)
RATE_LIMIT_WINDOW = 600.0
RATE_LIMIT_MAX_REQUESTS = 5


def _check_rate_limit(client_ip: str) -> bool:
    now = time.time()
    # Opportunistically drop IPs whose whole window has expired so the dict can't grow unbounded
    if len(_inquiry_rate_limits) > 1000:
        for ip in [k for k, v in _inquiry_rate_limits.items() if not v or now - v[-1] >= RATE_LIMIT_WINDOW]:
            _inquiry_rate_limits.pop(ip, None)
    timestamps = _inquiry_rate_limits[client_ip]
    valid_timestamps = [t for t in timestamps if now - t < RATE_LIMIT_WINDOW]
    _inquiry_rate_limits[client_ip] = valid_timestamps
    if len(valid_timestamps) >= RATE_LIMIT_MAX_REQUESTS:
        return False
    _inquiry_rate_limits[client_ip].append(now)
    return True


def _load_pushover_creds() -> tuple[Optional[str], Optional[str]]:
    """
    Safely retrieves Pushover credentials without ever logging or exposing values.
    Checks environment variables first, then reads .env files on CT 104 if present.
    """
    user_key = os.environ.get("PUSHOVER_USER_KEY")
    api_token = os.environ.get("PUSHOVER_API_TOKEN")
    if user_key and api_token:
        return user_key, api_token

    env_paths = [
        Path("/opt/apps/website-api/.env"),
        Path("/opt/apps/deal-hunter/.env"),
    ]
    for env_path in env_paths:
        if not env_path.is_file():
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if not user_key and k == "PUSHOVER_USER_KEY":
                        user_key = v
                    elif not api_token and k == "PUSHOVER_API_TOKEN":
                        api_token = v
        except Exception:
            pass
        if user_key and api_token:
            break

    return user_key, api_token


def _load_fanout_endpoints() -> tuple[Optional[str], Optional[str]]:
    """
    Safely retrieves optional NTFY_URL and DISCORD_WEBHOOK_URL.
    Checks environment variables first, then reads .env files on CT 104 if present.
    """
    ntfy_url = os.environ.get("NTFY_URL")
    discord_webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if ntfy_url and discord_webhook:
        return ntfy_url, discord_webhook

    env_paths = [
        Path("/opt/apps/website-api/.env"),
        Path("/opt/apps/deal-hunter/.env"),
    ]
    for env_path in env_paths:
        if not env_path.is_file():
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if not ntfy_url and k == "NTFY_URL":
                        ntfy_url = v
                    elif not discord_webhook and k == "DISCORD_WEBHOOK_URL":
                        discord_webhook = v
        except Exception:
            pass
        if ntfy_url and discord_webhook:
            break

    return ntfy_url, discord_webhook


def _sanitize_header_text(val: str) -> str:
    return re.sub(r"[\r\n]+", " ", val).strip()


def _build_reply_mailto(name: str, email_addr: str, tier: str, message: str, ts: float) -> str:
    """
    Builds an RFC-6068 mailto: link (strictly <= 500 chars for Pushover's 512-char URL limit)
    using %20 percent-encoding so mobile Gmail / Mail apps pre-fill To, Subject, and quoted body cleanly.
    """
    clean_email = _sanitize_header_text(email_addr)
    clean_name = _sanitize_header_text(name)
    clean_tier = _sanitize_header_text(tier or "General Inquiry")
    first_name = clean_name.split()[0] if clean_name else "there"
    subject = f"Re: Website Inquiry ({clean_tier})"
    dt_str = datetime.fromtimestamp(ts, tz=INQUIRY_TZ).strftime("%b %d, %Y at %-I:%M %p %Z")

    for max_quote in (180, 100, 40, 0):
        if max_quote > 0:
            snippet = message.strip()
            if len(snippet) > max_quote:
                snippet = snippet[:max_quote].rstrip() + "..."
            quoted = "\n".join(f"> {line}" for line in snippet.splitlines())
            body = f"Hi {first_name},\n\n\n\nOn {dt_str}, {clean_name} <{clean_email}> wrote:\n{quoted}"
            url = (
                f"mailto:{urllib.parse.quote(clean_email, safe='@._+-')}"
                f"?subject={urllib.parse.quote(subject, safe='')}"
                f"&body={urllib.parse.quote(body, safe='')}"
            )
        else:
            url = (
                f"mailto:{urllib.parse.quote(clean_email, safe='@._+-')}"
                f"?subject={urllib.parse.quote(subject, safe='')}"
            )
        if len(url) <= 500:
            return url

    return f"mailto:{urllib.parse.quote(clean_email, safe='@._+-')}"[:500]


async def _get_gmail_access_token(client: httpx.AsyncClient, force_refresh: bool = False) -> Optional[str]:
    global _gmail_cached_access_token, _gmail_cached_expires_at
    if not GMAIL_TOKEN_PATH.is_file():
        return None

    async with _gmail_token_lock:
        now = time.time()
        if not force_refresh and _gmail_cached_access_token and now < _gmail_cached_expires_at - 120:
            return _gmail_cached_access_token

        try:
            tok_data = json.loads(GMAIL_TOKEN_PATH.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading Gmail token file: %s", type(exc).__name__)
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

        _gmail_cached_access_token = access_token
        _gmail_cached_expires_at = now + expires_in

        try:
            tok_data["access_token"] = access_token
            tok_data["expires_in"] = int(expires_in)
            tmp_path = GMAIL_TOKEN_PATH.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(tok_data, indent=2), encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, GMAIL_TOKEN_PATH)
        except OSError:
            pass

        return access_token


async def _deliver_inquiry_to_gmail(
    inquiry_id: int,
    created_ts: float,
    name: str,
    email_addr: str,
    service_tier: str,
    message_body: str,
    attribution_block: str = "",
) -> None:
    """
    Imports website inquiries directly into the business Gmail inbox (INBOX + UNREAD + IMPORTANT,
    neverMarkSpam=true) with Reply-To set to the visitor's email for native 1-click Gmail replies.
    """
    if not GMAIL_TOKEN_PATH.is_file():
        return

    clean_name = _sanitize_header_text(name)
    clean_email = _sanitize_header_text(email_addr)
    tier_label = _sanitize_header_text(service_tier or "General Inquiry")
    dt = datetime.fromtimestamp(created_ts, tz=INQUIRY_TZ)
    dt_str = dt.strftime("%Y-%m-%d %I:%M:%S %p %Z")
    attr_section = f"{attribution_block}\n" if attribution_block else ""

    mime_msg = EmailMessage()
    mime_msg["From"] = formataddr((f"{clean_name} (Website Inquiry)", clean_email))
    mime_msg["To"] = formataddr(("Eli Burgess", WEBSITE_INBOX_ADDRESS))
    mime_msg["Reply-To"] = formataddr((clean_name, clean_email))
    mime_msg["Subject"] = f"Website Inquiry ({tier_label}) — {clean_name}"
    mime_msg["Date"] = format_datetime(dt)
    mime_msg["Message-ID"] = make_msgid(idstring=f"inquiry-{inquiry_id}", domain="eliburgessconsulting.com")
    mime_msg.set_content(
        "New inquiry submitted on eliburgessconsulting.com:\n\n"
        f"Name:  {clean_name}\n"
        f"Email: {clean_email}\n"
        f"Topic: {tier_label}\n"
        f"Time:  {dt_str}\n"
        f"{attr_section}"
        "------------------------------------------------------------\n\n"
        f"{message_body}\n\n"
        "------------------------------------------------------------\n"
        f"(Hit Reply in Gmail to respond directly to {clean_email})"
    )

    raw_b64 = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("ascii")
    import_url = "https://gmail.googleapis.com/gmail/v1/users/me/messages/import?neverMarkSpam=true&internalDateSource=dateHeader"
    payload = {
        "raw": raw_b64,
        "labelIds": ["INBOX", "UNREAD", "IMPORTANT"],
    }

    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            token = await _get_gmail_access_token(client, force_refresh=False)
            if not token:
                return
            resp = await client.post(
                import_url,
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                token = await _get_gmail_access_token(client, force_refresh=True)
                if token:
                    resp = await client.post(
                        import_url,
                        json=payload,
                        headers={"Authorization": f"Bearer {token}"},
                    )
            if resp.status_code >= 400:
                logger.warning("Gmail inquiry import returned HTTP %s", resp.status_code)
    except Exception as exc:
        logger.warning("Gmail inquiry delivery failed: %s", type(exc).__name__)


def init_db():
    try:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS inquiries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at REAL NOT NULL,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    service_tier TEXT NOT NULL,
                    message TEXT NOT NULL,
                    utm_source TEXT DEFAULT '',
                    utm_medium TEXT DEFAULT '',
                    utm_campaign TEXT DEFAULT '',
                    referrer TEXT DEFAULT '',
                    landing_page TEXT DEFAULT ''
                )
                """
            )
            existing_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(inquiries)").fetchall()
            }
            for col in ("utm_source", "utm_medium", "utm_campaign", "referrer", "landing_page"):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE inquiries ADD COLUMN {col} TEXT DEFAULT ''")
    except Exception:
        # Avoid crashing during module import if running in dev environment without /opt/apps permissions
        pass


init_db()

app.include_router(
    create_booking_router(
        db_path=DB_PATH,
        calendar_token_path=CALENDAR_TOKEN_PATH,
        website_inbox_address=WEBSITE_INBOX_ADDRESS,
        get_gmail_access_token=_get_gmail_access_token,
        load_pushover_creds=_load_pushover_creds,
        load_fanout_endpoints=_load_fanout_endpoints,
        build_reply_mailto=_build_reply_mailto,
    )
)


class InquiryRequest(BaseModel):
    name: str
    email: str
    service_tier: Optional[str] = "General Consulting / Coaching"
    message: str
    website_url: Optional[str] = ""
    utm_source: Optional[str] = ""
    utm_medium: Optional[str] = ""
    utm_campaign: Optional[str] = ""
    referrer: Optional[str] = ""
    landing_page: Optional[str] = ""

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        s = v.strip()
        if not (1 <= len(s) <= 200):
            raise ValueError("Name must be between 1 and 200 characters.")
        return s

    @field_validator("email")
    @classmethod
    def validate_email(cls, v: str) -> str:
        s = v.strip()
        if not (len(s) <= 254 and _EMAIL_RE.match(s)):
            raise ValueError("A valid email address is required (max 254 characters).")
        return s

    @field_validator("service_tier")
    @classmethod
    def validate_service_tier(cls, v: Optional[str]) -> str:
        if not v:
            return "General Consulting / Coaching"
        s = v.strip()
        if len(s) > 120:
            s = s[:120]
        return s

    @field_validator("message")
    @classmethod
    def validate_message(cls, v: str) -> str:
        s = v.strip()
        if not (1 <= len(s) <= 5000):
            raise ValueError("Message must be between 1 and 5000 characters.")
        return s


@app.get("/api/health")
async def health():
    """Sanitized health check endpoint returning no internal IP or port information."""
    rcfg = get_reminder_config(load_booking_config())
    return {
        "status": "online",
        "service": "website-api",
        "cluster": "proxmox-homelab",
        "booking_configured": CALENDAR_TOKEN_PATH.is_file(),
        "reminders_enabled": bool(rcfg.get("enabled", True) and GMAIL_TOKEN_PATH.is_file()),
        "timestamp": time.time(),
    }


@app.get("/api/projects")
async def list_projects():
    """Returns the 6 portfolio projects showcased on the site."""
    return {
        "projects": [
            {
                "id": "boredgamer-arena",
                "title": "BoredGamer Arena — Multi-Agent AI Board Game Engine",
                "category": "Reinforcement Learning & Game AI",
                "stack": ["Rust", "PyO3", "ONNX Runtime", "IS-MCTS", "FastAPI", "React"],
                "summary": "24/7 multiplayer & AI board game lounge hosting neural Kingdomino and Partnership Pinochle agents trained via self-play.",
                "live_demo_available": True,
                "project_url": "/projects/boredgamer-arena/",
                "external_url": "https://arena.eliburgessconsulting.com",
            },
            {
                "id": "research-bioinfo-hub",
                "title": "Local-First AI Research & Bioinformatics Knowledge Engine",
                "category": "RAG, Search & Bioinformatics",
                "stack": ["DuckDB BM25", "Zoekt", "FastMCP", "BLAST+", "FastAPI"],
                "summary": "Sub-10ms code search across 59 repositories, 135K+ arXiv preprint abstracts, and viral genomics databases exposed via Model Context Protocol (MCP).",
                "live_demo_available": True,
                "project_url": "/projects/research-hub/",
                "external_url": None,
            },
            {
                "id": "deal-hunter",
                "title": "eBay Homelab Deal Hunter — Autonomous Price Arbitrage & Scraper",
                "category": "Autonomous Scraping & Market Intelligence",
                "stack": ["Python", "FastAPI", "SQLite WAL", "Playwright", "Pushover API", "Docker"],
                "summary": "Autonomous eBay scraper & valuation engine tracking enterprise server gear, minipc clusters, and calculating live market benchmarks.",
                "live_demo_available": True,
                "project_url": "/projects/deal-hunter/",
                "external_url": None,
            },
            {
                "id": "coaching-payment-tracker",
                "title": "Automated Coaching Sync & Square Billing Pipeline",
                "category": "Business Automation",
                "stack": ["Python", "Google Calendar API", "Square API", "SQLite"],
                "summary": "Self-hosted billing pipeline that extracts coaching sessions from Google Calendar, stages client reviews, and automates Square invoicing.",
                "live_demo_available": False,
                "project_url": "/projects/coaching-payment-tracker/",
                "external_url": None,
            },
            {
                "id": "toddler-touch-screen-lock",
                "title": "Toddler Touch Screen Lock — Mobile Utility App",
                "category": "Android & Consumer Apps",
                "stack": ["Android", "Kotlin", "Accessibility Overlay", "Google Play"],
                "summary": "Published Android utility (Burgess Meditation LLC) that locks screen inputs during video playback so toddlers can watch without accidental taps.",
                "live_demo_available": False,
                "project_url": "/projects/toddler-touch-screen-lock/",
                "external_url": None,
            },
            {
                "id": "antigravity-mobile-gateway",
                "title": "Antigravity Remote Agent Orchestrator & Mobile Gateway",
                "category": "Agentic Systems & Infrastructure",
                "stack": ["Python", "FastAPI", "WebSockets", "WebAuthn Passkeys", "Tailscale"],
                "summary": "Passkey-authenticated mobile command center for dispatching and monitoring autonomous coding agents across Proxmox VMs and workstations.",
                "live_demo_available": False,
                "project_url": "/#projects",
                "external_url": None,
            },
        ]
    }


@app.post("/api/coaching/inquiry")
async def submit_inquiry(req: InquiryRequest, request: Request):
    """
    Submits a coaching inquiry with honeypot detection, per-IP rate limiting,
    WAL-mode SQLite persistence, and instant asynchronous Pushover notification.
    """
    # 1. Honeypot check: If website_url is filled out by automated bots, silently drop
    if req.website_url and req.website_url.strip():
        return {"ok": True, "inquiry_id": 0, "message": "Inquiry received."}

    # 2. In-memory per-IP rate limiting
    client_ip = (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    if not _check_rate_limit(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Too many inquiries submitted from this network. Please try again later.",
        )

    # 3. WAL-mode SQLite insertion (with optional first-touch attribution)
    created_ts = time.time()
    tier_label = _sanitize_header_text(req.service_tier or "General")
    clean_name = _sanitize_header_text(req.name)
    clean_email = _sanitize_header_text(req.email)
    utm_source = _sanitize_header_text(req.utm_source or "")[:120]
    utm_medium = _sanitize_header_text(req.utm_medium or "")[:120]
    utm_campaign = _sanitize_header_text(req.utm_campaign or "")[:160]
    referrer = _sanitize_header_text(req.referrer or "")[:300]
    landing_page = _sanitize_header_text(req.landing_page or "")[:240]

    attr_lines: List[str] = []
    if utm_source:
        src = utm_source
        if utm_medium:
            src += f" / {utm_medium}"
        if utm_campaign:
            src += f" ({utm_campaign})"
        attr_lines.append(f"Source: {src}")
    if referrer:
        attr_lines.append(f"Referrer: {referrer}")
    if landing_page:
        attr_lines.append(f"Landing: {landing_page}")
    attribution_block = "\n".join(attr_lines)

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        cur = conn.execute(
            """
            INSERT INTO inquiries (
                created_at, name, email, service_tier, message,
                utm_source, utm_medium, utm_campaign, referrer, landing_page
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                created_ts,
                clean_name,
                clean_email,
                tier_label,
                req.message,
                utm_source,
                utm_medium,
                utm_campaign,
                referrer,
                landing_page,
            ),
        )
        inquiry_id = int(cur.lastrowid or 0)

    # 4. Concurrent Pushover (with 1-tap mailto: reply button), Gmail Inbox import, and optional fan-out
    async def _send_pushover() -> None:
        user_key, api_token = _load_pushover_creds()
        if not (user_key and api_token):
            return
        reply_mailto = _build_reply_mailto(clean_name, clean_email, tier_label, req.message, created_ts)
        attr_suffix = f"\n{attribution_block}" if attribution_block else ""
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                await client.post(
                    "https://api.pushover.net/1/messages.json",
                    data={
                        "token": api_token,
                        "user": user_key,
                        "title": f"Website Inquiry: {tier_label} — {clean_name}"[:250],
                        "message": f"From: {clean_name} ({clean_email})\nTopic: {tier_label}{attr_suffix}\n\n{req.message[:700]}",
                        "url": reply_mailto,
                        "url_title": f"Reply in Gmail ({clean_email})"[:100],
                    },
                )
        except Exception as exc:
            logger.warning("Pushover inquiry delivery failed: %s", type(exc).__name__)

    async def _send_fanout() -> None:
        ntfy_url, discord_webhook = _load_fanout_endpoints()
        attr_suffix = f"\n{attribution_block}" if attribution_block else ""
        if ntfy_url:
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    body_text = f"From: {clean_name} <{clean_email}>\nTopic: {tier_label}{attr_suffix}\n\n{req.message}"
                    await client.post(
                        ntfy_url,
                        content=body_text.encode("utf-8"),
                        headers={
                            "Title": f"New Website Inquiry ({tier_label})",
                            "Content-Type": "text/plain; charset=utf-8",
                        },
                    )
            except Exception:
                pass

        if discord_webhook:
            try:
                async with httpx.AsyncClient(timeout=3.0) as client:
                    discord_payload = {
                        "content": f"**New Website Inquiry ({tier_label})**\nFrom: {clean_name} <{clean_email}>{attr_suffix}\n\n{req.message[:1800]}"
                    }
                    await client.post(discord_webhook, json=discord_payload)
            except Exception:
                pass

    await asyncio.gather(
        _send_pushover(),
        _deliver_inquiry_to_gmail(
            inquiry_id,
            created_ts,
            clean_name,
            clean_email,
            tier_label,
            req.message,
            attribution_block=attribution_block,
        ),
        _send_fanout(),
        return_exceptions=True,
    )

    return {
        "ok": True,
        "inquiry_id": inquiry_id,
        "message": "Inquiry received and stored on homelab.",
    }


@app.get("/api/arena/status")
async def arena_status():
    """
    Proxies live telemetry from BoredGamer Arena game server (CT 105).
    Sanitizes response (no internal port/IP) and provides graceful degradation on timeout.
    """
    fallback = {
        "online": False,
        "status": "offline",
        "games_count": 2,
        "active_tables": 0,
        "playing_tables": 0,
        "active_players": 0,
        "seated_humans": 0,
        "spectators": 0,
        "kingdomino_bots": 12,
        "pinochle_bots": 5,
        "arena_url": "https://arena.eliburgessconsulting.com",
    }
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get("http://192.168.0.109:8400/api/health")
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "online": True,
                    "status": data.get("status", "ok"),
                    "games_count": data.get("games_count", 2),
                    "active_tables": data.get("active_tables", 0),
                    "playing_tables": data.get("playing_tables", 0),
                    "active_players": data.get("active_players", 0),
                    "seated_humans": data.get("seated_humans", 0),
                    "spectators": data.get("spectators", 0),
                    "kingdomino_bots": data.get("kingdomino_bots", 12),
                    "pinochle_bots": data.get("pinochle_bots", 5),
                    "arena_url": "https://arena.eliburgessconsulting.com",
                }
    except Exception:
        pass
    return fallback


@app.get("/api/deal-hunter/summary")
async def deal_hunter_summary():
    """
    Reads summary statistics and market benchmarks from eBay Deal Hunter SQLite DB in read-only mode.
    """
    if not DEAL_HUNTER_DB.is_file():
        return {
            "available": False,
            "total_tracked_items": 0,
            "active_deals_count": 0,
            "top_discount_pct": 0.0,
            "rule_names": [],
            "benchmarks": [],
        }

    try:
        with sqlite3.connect(f"file:{DEAL_HUNTER_DB}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            active_deals = conn.execute(
                "SELECT COUNT(*) FROM items WHERE status='ACTIVE' AND savings_pct > 0"
            ).fetchone()[0]
            top_discount = conn.execute(
                "SELECT ROUND(COALESCE(MAX(savings_pct), 0), 1) FROM items WHERE status='ACTIVE'"
            ).fetchone()[0] or 0.0
            rule_rows = conn.execute(
                "SELECT DISTINCT rule_name FROM items WHERE status='ACTIVE' AND savings_pct > 0 ORDER BY rule_name"
            ).fetchall()
            rule_names = [r["rule_name"] for r in rule_rows if r["rule_name"]]

            bench_rows = conn.execute(
                """
                SELECT id, rule_name, config_tier, sample_count, median_price, p20_price, min_price, max_price, avg_price, last_updated_at
                FROM market_benchmarks
                ORDER BY sample_count DESC
                LIMIT 40
                """
            ).fetchall()
            benchmarks = [dict(r) for r in bench_rows]

            return {
                "available": True,
                "total_tracked_items": total_items,
                "active_deals_count": active_deals,
                "top_discount_pct": float(top_discount),
                "rule_names": rule_names,
                "benchmarks": benchmarks,
            }
    except Exception:
        return {
            "available": False,
            "total_tracked_items": 0,
            "active_deals_count": 0,
            "top_discount_pct": 0.0,
            "rule_names": [],
            "benchmarks": [],
        }


@app.get("/api/deal-hunter/deals")
async def deal_hunter_deals(
    rule_name: Optional[str] = None,
    min_ram_gb: Optional[int] = None,
    max_price: Optional[float] = None,
    config_tier: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = Query(default=150, ge=1, le=250),
):
    """
    Queries active deals with positive savings from eBay Deal Hunter SQLite DB in read-only mode.
    Uses parameterized SQL exclusively to prevent any injection.
    """
    if not DEAL_HUNTER_DB.is_file():
        return {"available": False, "count": 0, "deals": []}

    try:
        conditions = ["status = 'ACTIVE'", "savings_pct > 0"]
        params: List[Any] = []

        if rule_name:
            conditions.append("rule_name = ?")
            params.append(rule_name)

        if min_ram_gb is not None:
            conditions.append("COALESCE(detected_ram_gb, 0) >= ?")
            params.append(min_ram_gb)

        if max_price is not None:
            conditions.append("total_price <= ?")
            params.append(max_price)

        if config_tier:
            conditions.append("config_tier = ?")
            params.append(config_tier)

        if q:
            conditions.append("title LIKE ?")
            params.append(f"%{q}%")

        where_clause = " AND ".join(conditions)
        sql = f"""
            SELECT item_id, rule_name, title, price, shipping_cost, total_price,
                   currency, buying_format, condition_name, item_url, image_url,
                   seller_feedback_score, seller_positive_percent, config_tier,
                   detected_cpu, detected_ram_gb, detected_storage, effective_ceiling,
                   savings_dollars, savings_pct, last_seen_at
            FROM items
            WHERE {where_clause}
            ORDER BY savings_pct DESC
            LIMIT ?
        """
        params.append(limit)

        with sqlite3.connect(f"file:{DEAL_HUNTER_DB}?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(sql, params).fetchall()
            deals = [dict(r) for r in rows]

            return {
                "available": True,
                "count": len(deals),
                "deals": deals,
            }
    except Exception:
        return {"available": False, "count": 0, "deals": []}


@app.get("/api/research/status")
async def research_status():
    """
    Proxies health & index telemetry from Research & Bioinformatics Hub (CT 107).
    Strictly whitelists counts and sanitized job statuses, discarding internal paths/errors.
    """
    fallback = {
        "online": False,
        "status": "offline",
        "arxiv_papers": 137700,
        "viral_records": 19625,
        "pmc_articles": 0,
        "zoekt_shards": 65,
        "zim_count": 4,
        "zim_archives": [],
        "repositories_indexed": 59,
        "jobs_status": {},
    }
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get("http://192.168.0.111:8080/api/health")
            if resp.status_code == 200:
                data = resp.json()
                counts = data.get("counts") or {}
                jobs = data.get("jobs") or {}
                zoekt_sync = jobs.get("zoekt_sync") if isinstance(jobs.get("zoekt_sync"), dict) else {}

                jobs_status = {
                    k: v.get("status", "unknown")
                    for k, v in jobs.items()
                    if isinstance(v, dict)
                }

                return {
                    "online": True,
                    "status": data.get("status", "ok"),
                    "arxiv_papers": counts.get("arxiv_papers", data.get("arxiv_papers", 0)),
                    "viral_records": counts.get("viral_records", data.get("viral_records", 0)),
                    "pmc_articles": counts.get("pmc_articles", data.get("pmc_articles", 0)),
                    "zoekt_shards": data.get("zoekt_shards", 0),
                    "zim_count": data.get("zim_count", 0),
                    "zim_archives": data.get("zim_archives", []),
                    "repositories_indexed": zoekt_sync.get("repositories_indexed", 0),
                    "jobs_status": jobs_status,
                }
    except Exception:
        pass
    return fallback


@app.get("/api/valheim/status")
async def valheim_status():
    """
    Retrieves Valheim dedicated server telemetry (CT 105).
    Enforces a strict security whitelist: NEVER exposes server password, IP addresses, join code, or player list.
    """
    fallback = {
        "online": False,
        "status": "Offline",
        "player_count": 0,
        "world": "",
        "server_name": "",
        "uptime": "",
        "active_mods": [],
    }
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get("http://192.168.0.105:8088/api/status")
            if resp.status_code == 200:
                data = resp.json()
                # Never advertise access-control details (e.g. a "NoServerPassword" mod) publicly
                mods = [
                    str(m)
                    for m in (data.get("active_mods") or [])
                    if "password" not in str(m).lower()
                ]
                return {
                    "online": True,
                    "status": data.get("status", "Online"),
                    "player_count": data.get("player_count", 0),
                    "world": data.get("world", ""),
                    "server_name": data.get("server_name", ""),
                    "uptime": data.get("uptime", ""),
                    "active_mods": mods,
                }
    except Exception:
        pass
    return fallback

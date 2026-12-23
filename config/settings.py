"""
Django settings for the Zinwe backend.

Every value is read from the environment (a local `.env` is loaded if present)
and falls back to a safe *local development* default. See `.env.example`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")


def env_str(name: str, default: str) -> str:
    """Return an env var as a stripped string, or `default` when unset/blank."""
    value = os.environ.get(name, "").strip()
    return value or default


def env_bool(name: str, default: bool) -> bool:
    """Parse truthy env values: 1/true/yes/on (case-insensitive)."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str) -> list[str]:
    """Parse a comma-separated env var into a list of non-empty items."""
    return [item.strip() for item in env_str(name, default).split(",") if item.strip()]


def env_json_list(name: str) -> list:
    """Parse an env var holding a JSON array; returns [] when unset or malformed."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return value if isinstance(value, list) else []


# --- Core -------------------------------------------------------------------

# INSECURE local-dev fallback. Never used in a real deployment: set DJANGO_SECRET_KEY.
SECRET_KEY = env_str(
    "DJANGO_SECRET_KEY",
    "django-insecure-zinwe-LOCAL-DEV-ONLY-do-not-use-in-production",
)
DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "rest_framework",
    "rest_framework.authtoken",
    "corsheaders",
    # Zinwe apps (user-facing names: z-auth, z-anaytics, z-notification, z-main, z-devices)
    "z_auth",
    "z_analytics",
    "z_notification",
    "z_main",
    "z_devices",
    "z_adminapi",
    "z_support",
    "z_blog",
    "z_forms",
    "z_payments",
    "z_marketing",
    "z_versions",
    "z_chat",
    "z_apps",  # v1.7 BE-03 member sign-in (later BE-04 phone push, BE-07 app versions)
    "z_live",  # v1.7 BE-01 live updates channel (outbox, switches, ticket; z_live.app is the socket process)
    "z_notes",  # v1.9 BE-08 notes and Secret cards (specs/v19.md §3, §4)
    "z_voice",  # v1.9 BE-09 cloud voice to text + the AI minutes ledger (specs/v19.md §8)
    "z_drive",  # v1.8 BE-05 Google Drive (drive.file only; encrypted tokens; upload rules)
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serves /static/ under any server (uvicorn doesn't serve files); right after SecurityMiddleware.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # CorsMiddleware must sit as high as possible, before CommonMiddleware.
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # v1.7 BE-07 (core §6): an app below the staff minimum version gets 426 on /api/ (inside CORS, so it can read it).
    "z_apps.middleware.AppVersionGate",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        # Project templates first: admin/base_site.html carries the Zinwe branding.
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# --- Database ---------------------------------------------------------------

# Local dev: SQLite. Deployments (dev/prod flavours): PostgreSQL, selected by setting DB_NAME.
# CONN_MAX_AGE stays 0 under ASGI: sync views run on a thread pool, so persistent
# connections would be held per thread and never reused (Django docs).
DB_NAME = env_str("DB_NAME", "")
if DB_NAME:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": DB_NAME,
            "USER": env_str("DB_USER", DB_NAME),
            "PASSWORD": env_str("DB_PASSWORD", ""),
            "HOST": env_str("DB_HOST", "127.0.0.1"),
            "PORT": env_str("DB_PORT", "5432"),
            "CONN_MAX_AGE": 0,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            "CONN_MAX_AGE": 0,
            # v1.7 (core §9, §10.4 P5): the live process (z_live) is a second writer (delivery marks), so wait for a
            # lock instead of failing at once with "database is locked".
            "OPTIONS": {"timeout": 20},
        }
    }

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "zinwe-local",
    }
}

# --- Auth -------------------------------------------------------------------

AUTH_USER_MODEL = "z_auth.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# The test suite creates many users; PBKDF2 at full strength makes it crawl.
# Only ever applies to `manage.py test`.
if sys.argv[1:2] == ["test"]:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# --- I18N / time ------------------------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

# --- Static -----------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    # Gzip/Brotli-compressed copies on collectstatic. Not the Manifest variant:
    # that needs collectstatic before every run, including tests.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

# In DEBUG, WhiteNoise serves straight from app static dirs (no collectstatic needed).
# Outside DEBUG it serves STATIC_ROOT, so run `manage.py collectstatic` on deploy.
WHITENOISE_USE_FINDERS = DEBUG
WHITENOISE_AUTOREFRESH = DEBUG

# --- Media (uploads) -------------------------------------------------------
# Payment proofs live here. Never served publicly: there is no MEDIA_URL route;
# staff download through the admin, owners through an authenticated endpoint.
MEDIA_ROOT = Path(env_str("DJANGO_MEDIA_ROOT", str(BASE_DIR / "media")))
MEDIA_URL = "media/"
# v1.5 files shared in chat (z_chat.files): the server never stores one. The bytes stream from the sender's device
# through the relay (z_relay.app, its own process, memory only), served at /relay/ on the same host by nginx.
# ZINWE_RELAY_BASE overrides where tickets point (local dev: "http://127.0.0.1:8100" when the relay runs alone).
ZINWE_RELAY_BASE = env_str("ZINWE_RELAY_BASE", "").rstrip("/")
# Uploads above this size are streamed to a temp file instead of memory.
FILE_UPLOAD_MAX_MEMORY_SIZE = 2_621_440  # 2.5 MB
# Non-file request body limit (JSON, form fields). Files don't count towards it.
DATA_UPLOAD_MAX_MEMORY_SIZE = 2_621_440  # 2.5 MB

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Django REST framework --------------------------------------------------

# Only trust X-Forwarded-For when running behind a known reverse proxy.
ZINWE_TRUST_X_FORWARDED_FOR = env_bool("ZINWE_TRUST_X_FORWARDED_FOR", False)

_renderers = ["rest_framework.renderers.JSONRenderer"]
if DEBUG:
    _renderers.append("rest_framework.renderers.BrowsableAPIRenderer")

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    # Secure by default: public endpoints opt out with AllowAny explicitly.
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": _renderers,
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    # Throttle identity: REMOTE_ADDR unless behind a trusted proxy (then the
    # proxy-appended hop). Without this DRF would trust a client-sent XFF header.
    "NUM_PROXIES": 1 if ZINWE_TRUST_X_FORWARDED_FOR else 0,
    "DEFAULT_THROTTLE_RATES": {
        "early_access": "20/hour",
        "device_enroll": "60/hour",
        "auth_signup": "10/hour",
        # Failed logins per email + IP (J5-22: offices share one IP behind CGNAT); every login per IP has a
        # much higher ceiling so one address can't spray many accounts.
        "auth_login": "20/hour",
        "auth_login_ip": "300/hour",
        "auth_otp": "30/hour",
        "auth_social": "60/hour",
        "alert_email": "60/hour",
        "report_send": "30/hour",
        "support": "30/hour",
        "payment_submit": "10/hour",
        "feedback": "20/hour",
        "issues": "10/hour",
        "quote_email": "10/hour",
        "quote_public": "120/hour",
        "upi_qr": "60/hour",
        "member_feedback": "10/hour",
        "member_issues": "10/hour",  # F-13: Report an issue from the Zinwe window, per PC
        "online_payment": "60/hour",
        "coupon_check": "60/hour",  # F-21: guessing codes
        "contact": "10/hour",
        # Device-token endpoints, per enrolled PC (z_devices.authentication.DeviceScopedThrottle, FIX-006). Far
        # above what the agent sends: a heartbeat every 60 s (+ one per log in / break), events every 30 s in up to
        # 20 batches (plus one-by-one retries of a refused batch), metrics in a few batches after each heartbeat.
        "device_heartbeat": env_str("ZINWE_THROTTLE_DEVICE_HEARTBEAT", "120/min"),
        "device_events": env_str("ZINWE_THROTTLE_DEVICE_EVENTS", "300/min"),
        # The site set: fetched only when it changes, plus a retry each heartbeat after a failed fetch.
        "device_blocklist": env_str("ZINWE_THROTTLE_DEVICE_BLOCKLIST", "120/hour"),
        "device_metrics": env_str("ZINWE_THROTTLE_DEVICE_METRICS", "60/min"),
        # FR-20: the member's task taps (seen, start, a step ticked...) from their Zinwe window, per PC.
        "device_tasks": env_str("ZINWE_THROTTLE_DEVICE_TASKS", "120/min"),
        # v1.4 team chat from the Zinwe window: the open chat polls every 3 s, the list every 15 s, per PC.
        "device_chat": env_str("ZINWE_THROTTLE_DEVICE_CHAT", "300/min"),
        # FR-44: picture writes (set / upload / remove), per owner account and per PC.
        "member_picture": env_str("ZINWE_THROTTLE_MEMBER_PICTURE", "30/hour"),
        "device_picture": env_str("ZINWE_THROTTLE_DEVICE_PICTURE", "30/hour"),
        # v1.7 BE-03 member sign-in (z_apps, core §4.1, §4.1.1, §9). IP-keyed scopes use DRF's NUM_PROXIES-aware
        # ident (the hop nginx appended), never the client-sent first X-Forwarded-For hop.
        "member_otp": "30/hour",          # code requests, per IP (the code itself: 5 sends/hour per email, z_auth.otp)
        "member_login": "20/hour",        # FAILED verifies, per email + IP
        "member_login_ip": "300/hour",    # every verify / select, per IP
        "review_login": "10/hour",        # Play reviewer code tries, per email (only for a listed reviewer email)
        "review_login_ip": "30/hour",     # Play reviewer code tries, per IP
        # Signed-in member housekeeping, per member, apart from the task bucket (device_tasks) so busy task calls can
        # never block them; signing out has its own bucket, so it always works (X-14).
        "member_session": "120/min",      # me / sessions list / consent
        "member_sign_out": "30/min",      # logout, sign out one session, sign out everywhere
        # v1.7 BE-01 (core §3.12): live tickets and config checks, per subject (o<owner> / m<member>).
        "live_ticket": "60/min",
        # v1.7 BE-04 / BE-07 (core §9): phone push registration per caller, push settings per caller, and the
        # public app version check per IP.
        "push_device": "30/hour",
        "push_settings": "120/min",
        "app_version": "600/hour",
        # v1.7 D9 (CHAT-03, core C43): link previews, per member / PC / owner. Answers are cached per URL, so a
        # chat full of the same link costs one fetch; this caps how many different links one caller can make us open.
        "chat_preview": env_str("ZINWE_THROTTLE_CHAT_PREVIEW", "60/min"),
        # v1.8 FILE-01 (spec v18 §3.14): starting a Google Drive connect, per owner.
        "drive_connect": "10/hour",
        # v1.8 FILE-02 (spec v18 §3.14): Google Drive upload sessions, per caller (owner, PC or member session).
        "drive_session": env_str("ZINWE_THROTTLE_DRIVE_SESSION", "120/hour"),
        # v1.8 BE-06 (specs/v18.md §3.14): the Home summaries, per member / per owner account.
        "summary": env_str("ZINWE_THROTTLE_SUMMARY", "60/min"),
        # v1.9 NOTE-03 (specs/v19.md §4.5): Secret card reveals per person (owner, member: PC and phones together),
        # both limits at once.
        "secret_reveal": env_str("ZINWE_THROTTLE_SECRET_REVEAL", "60/hour"),
        "secret_reveal_burst": env_str("ZINWE_THROTTLE_SECRET_REVEAL_BURST", "10/min"),
        # v1.9 BE-09 (specs/v19.md §8.2, §13): cloud voice to text per person (member / PC / owner), and the usage card.
        "voice": env_str("ZINWE_THROTTLE_VOICE", "60/hour"),
        "voice_usage": env_str("ZINWE_THROTTLE_VOICE_USAGE", "120/min"),
        "app_invite": env_str("ZINWE_THROTTLE_APP_INVITE", "10/hour"),  # v2.0 V13, per owner
        # v1.8 CHAT-05 / FILE-03 (spec v18 §3.14): Drive file search ({P}search/) and the owner's Storage list.
        "files_search": env_str("ZINWE_THROTTLE_FILES_SEARCH", "120/min"),
        "storage_list": env_str("ZINWE_THROTTLE_STORAGE_LIST", "120/min"),
    },
    # Adds `retry_after` (seconds) to every 429 body.
    "EXCEPTION_HANDLER": "z_main.exceptions.exception_handler",
}

# --- CORS -------------------------------------------------------------------

CORS_ALLOWED_ORIGINS = env_list(
    "CORS_ALLOWED_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
)
# v1.7 BE-07 (core §6): browser clients send `X-Zinwe-App` (web/1.7.0, member web), so it must pass the preflight.
from corsheaders.defaults import default_headers as _cors_default_headers  # noqa: E402

CORS_ALLOW_HEADERS = (*_cors_default_headers, "x-zinwe-app")

# --- Deployment security ----------------------------------------------------
# Off by default so local dev and plain-HTTP servers work. Turn DJANGO_HTTPS on
# once nginx terminates TLS: secure cookies + trust nginx's X-Forwarded-Proto.

CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", "")
if env_bool("DJANGO_HTTPS", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(env_str("DJANGO_HSTS_SECONDS", "0"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = SECURE_HSTS_SECONDS > 0
SECURE_REFERRER_POLICY = "same-origin"

# --- Email ------------------------------------------------------------------

EMAIL_BACKEND = env_str("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = env_str("DEFAULT_FROM_EMAIL", "Zinwe <hello@zinwe.io>")
SERVER_EMAIL = DEFAULT_FROM_EMAIL
# The blog newsletter sends from its own domain (authenticated in the same Brevo account), so spam reports on
# bulk mail never touch the reputation of zinwe.io's sign-in codes and invoices. Replies go to the main inbox.
ZINWE_NEWSLETTER_FROM = env_str("ZINWE_NEWSLETTER_FROM", "Zinwe <hello@zinwe.tech>")
ZINWE_NEWSLETTER_REPLY_TO = env_str("ZINWE_NEWSLETTER_REPLY_TO", "hello@zinwe.tech")
# The newsletter's own SMTP account. Until this host is set the newsletter stays on the primary SMTP as
# DEFAULT_FROM_EMAIL: zinwe.tech only sends once an account is authenticated to sign for it.
EMAIL_NEWSLETTER_HOST = env_str("EMAIL_NEWSLETTER_HOST", "")
EMAIL_NEWSLETTER_PORT = int(env_str("EMAIL_NEWSLETTER_PORT", "587"))
EMAIL_NEWSLETTER_HOST_USER = env_str("EMAIL_NEWSLETTER_HOST_USER", "")
EMAIL_NEWSLETTER_HOST_PASSWORD = env_str("EMAIL_NEWSLETTER_HOST_PASSWORD", "")
EMAIL_NEWSLETTER_USE_TLS = env_bool("EMAIL_NEWSLETTER_USE_TLS", True)
# Cold outreach (z_marketing) never shares the product mail account: it has its own mailbox SMTP, and nothing is
# sent until this host is set. Brevo requires opted-in recipients, and a suspended Brevo account would stop sign-in
# codes and invoices. No fallback: a failed outreach email simply stays due.
ZINWE_OUTREACH_FROM = env_str("ZINWE_OUTREACH_FROM", "Vishal Shakaya <hello@zinwe.tech>")
ZINWE_OUTREACH_REPLY_TO = env_str("ZINWE_OUTREACH_REPLY_TO", "hello@zinwe.tech")
ZINWE_OUTREACH_POSTAL_ADDRESS = env_str(
    "ZINWE_OUTREACH_POSTAL_ADDRESS",
    "SKYTECHNO, Plot No-42, Shiv Park, Kakrola, Near NSUT College, Dwarka Sector 14, New Delhi 110078, India",
)
EMAIL_OUTREACH_HOST = env_str("EMAIL_OUTREACH_HOST", "")
EMAIL_OUTREACH_PORT = int(env_str("EMAIL_OUTREACH_PORT", "587"))
EMAIL_OUTREACH_HOST_USER = env_str("EMAIL_OUTREACH_HOST_USER", "")
EMAIL_OUTREACH_HOST_PASSWORD = env_str("EMAIL_OUTREACH_HOST_PASSWORD", "")
EMAIL_OUTREACH_USE_TLS = env_bool("EMAIL_OUTREACH_USE_TLS", True)
# Shared with the Apps Script in the team's sheet. Empty: the sheet import is off.
ZINWE_SHEET_IMPORT_TOKEN = env_str("ZINWE_SHEET_IMPORT_TOKEN", "")
# Seconds between two outreach emails: one person writing, not a blast.
ZINWE_OUTREACH_GAP_SECONDS = int(env_str("ZINWE_OUTREACH_GAP_SECONDS", "45"))
# What the DNS check in admin -> Marketing -> Settings looks for (Zoho defaults).
ZINWE_OUTREACH_SPF_INCLUDE = env_str("ZINWE_OUTREACH_SPF_INCLUDE", "include:zoho.in")
ZINWE_OUTREACH_DKIM_SELECTOR = env_str("ZINWE_OUTREACH_DKIM_SELECTOR", "zmail")
# WhatsApp outreach (z_marketing/whatsapp.py): staff send every message by hand. With a key, Claude personalises each
# draft from the contact's Useful Info; empty: drafts are the templates with the name and business filled in.
ANTHROPIC_API_KEY = env_str("ANTHROPIC_API_KEY", "")
ZINWE_WA_MODEL = env_str("ZINWE_WA_MODEL", "claude-opus-5-5")
# Weekly new version plan (z_versions): Claude drafts it from the week's feedback and issue reports.
ZINWE_PLAN_MODEL = env_str("ZINWE_PLAN_MODEL", "claude-opus-5-5")
# Founder mail: internal reports and notifications (the weekly new version plan). Empty: not emailed.
ZINWE_FOUNDER_EMAIL = env_str("ZINWE_FOUNDER_EMAIL", "vishalshakaya.feelsafe@gmail.com")
EMAIL_HOST = env_str("EMAIL_HOST", "localhost")
EMAIL_PORT = int(env_str("EMAIL_PORT", "25"))
EMAIL_HOST_USER = env_str("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env_str("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", False)
# Seconds per SMTP connection: a dead mail server must not hang a request (Django's default is none).
EMAIL_TIMEOUT = int(env_str("EMAIL_TIMEOUT", "20"))
# Fallback SMTP for EMAIL_BACKEND=z_notification.backends.FailoverEmailBackend: used when the primary
# above fails (daily limit, auth/IP block, outage). Gmail sends only as its own address, hence _FROM.
EMAIL_FALLBACK_HOST = env_str("EMAIL_FALLBACK_HOST", "")
EMAIL_FALLBACK_PORT = int(env_str("EMAIL_FALLBACK_PORT", "587"))
EMAIL_FALLBACK_HOST_USER = env_str("EMAIL_FALLBACK_HOST_USER", "")
EMAIL_FALLBACK_HOST_PASSWORD = env_str("EMAIL_FALLBACK_HOST_PASSWORD", "")
EMAIL_FALLBACK_USE_TLS = env_bool("EMAIL_FALLBACK_USE_TLS", True)
EMAIL_FALLBACK_FROM = env_str("EMAIL_FALLBACK_FROM", "")
EMAIL_FAILOVER_PAUSE_SECONDS = int(env_str("EMAIL_FAILOVER_PAUSE_SECONDS", "600"))
# Folder for django.core.mail.backends.filebased.EmailBackend (browser end-to-end runs read OTPs here).
EMAIL_FILE_PATH = env_str("EMAIL_FILE_PATH", str(BASE_DIR / "sent-emails"))

# --- Zinwe ------------------------------------------------------------------

ZINWE_VERSION = "0.1.0"
# FR-37: which environment this is ("prod", "dev"; the Logs page names it). Empty = read it from the release path
# (/srv/zinwe/<flavour>/releases/...) or "local" on a developer PC (z_analytics.ops.environment).
ZINWE_ENV = env_str("ZINWE_FLAVOUR", "")
ZINWE_TEAM_NOTIFY_EMAIL = env_str("ZINWE_TEAM_NOTIFY_EMAIL", "hello@zinwe.io")
# The customer website/dashboard, for links in emails (prod: https://zinwe.io).
ZINWE_APP_URL = env_str("ZINWE_APP_URL", "http://localhost:5173").rstrip("/")

# Social sign-in (FR-38). A provider is offered only when both its id and secret are set (z_auth/social.py).
GOOGLE_OAUTH_CLIENT_ID = env_str("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = env_str("GOOGLE_OAUTH_CLIENT_SECRET", "")
LINKEDIN_CLIENT_ID = env_str("LINKEDIN_CLIENT_ID", "")
LINKEDIN_CLIENT_SECRET = env_str("LINKEDIN_CLIENT_SECRET", "")
# Where LinkedIn may send people back to (exact match, one per site). Default: this site's /auth/linkedin/callback.
LINKEDIN_REDIRECT_URIS = env_list("LINKEDIN_REDIRECT_URIS", f"{ZINWE_APP_URL}/auth/linkedin/callback")
# Version (date) of the Terms, Privacy, Refund, Cookie, Disclaimer and Acceptable Use policies that
# owners accept at sign-up and with each payment. Bump it when the Terms change: every owner on an
# older version is then asked once, in the dashboard, to accept the new one (POST auth/terms/accept/).
# v2.0 LEGAL-06 (specs/v20.md V14): a code constant, never an env step. It moves to the day the lawyer-approved texts
# go live (the LG review is still open), in one backend + site commit (zinwe-frontend legal.ts LEGAL_VERSION) merged
# before R4 step A. z_main/checks.py refuses a value that isn't a YYYY-MM-DD date.
ZINWE_LEGAL_VERSION = "2026-10-23"
# Who issues invoices (shown on the printable invoice in Billing). Set the real values in .env.
ZINWE_INVOICE_SELLER = {
    "name": env_str("ZINWE_INVOICE_SELLER_NAME", "SKYTECHNO"),
    "address": env_str("ZINWE_INVOICE_SELLER_ADDRESS", "New Delhi, India"),
    "email": env_str("ZINWE_INVOICE_SELLER_EMAIL", "hello@zinwe.io"),
    "gstin": env_str("ZINWE_INVOICE_SELLER_GSTIN", ""),
}
# GST on invoices (z_auth.pricing). Charged only when the seller GSTIN above is set. Customers in India pay
# 18% on top: CGST + SGST when their state is the seller's, IGST otherwise. Customers outside India pay in
# USD with no GST: an export of services under a Letter of Undertaking (LUT), whose ARN goes on the invoice.
ZINWE_GST = {
    "rate": 18,
    "seller_state": env_str("ZINWE_GST_SELLER_STATE", "Delhi"),
    "sac": env_str("ZINWE_GST_SAC", "998314"),
    "lut_arn": env_str("ZINWE_GST_LUT_ARN", ""),
}
# Skydo: how customers outside India pay (z_auth.billing.payment_instructions). The US account takes
# ACH / wire transfers; a per-customer Skydo payment link (card or US bank) is set in the admin app's
# Subscriptions page. Empty values are hidden.
ZINWE_SKYDO_ACCOUNT = {
    "account_name": env_str("ZINWE_SKYDO_ACCOUNT_NAME", ""),
    "bank_name": env_str("ZINWE_SKYDO_BANK_NAME", ""),
    "account_number": env_str("ZINWE_SKYDO_ACCOUNT_NUMBER", ""),
    "routing_number": env_str("ZINWE_SKYDO_ROUTING_NUMBER", ""),
    "account_type": env_str("ZINWE_SKYDO_ACCOUNT_TYPE", "Checking"),
    "swift": env_str("ZINWE_SKYDO_SWIFT", ""),
}
# The general Skydo payment page (card or US bank), shown when a customer has no payment link of their own.
ZINWE_SKYDO_PAYMENT_URL = env_str("ZINWE_SKYDO_PAYMENT_URL", "")
# Online payment (z_payments): Razorpay Standard Checkout for customers billed in rupees. On only when both keys
# are set and ZINWE_RAZORPAY_ENABLED isn't "false" (the kill switch: the manual ways to pay always stay). The
# key id is public (it goes to the browser); the secrets never leave the server. Test keys (rzp_test_) are
# refused on the live site unless ZINWE_RAZORPAY_ALLOW_TEST is set, so nobody can "pay" with a test card there.
RAZORPAY_KEY_ID = env_str("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = env_str("RAZORPAY_KEY_SECRET", "")
# Dashboard → Webhooks secret (payment.captured, order.paid): catches payments whose browser closed before
# confirming. Optional; without it the hourly check (run_jobs) still finds them.
RAZORPAY_WEBHOOK_SECRET = env_str("RAZORPAY_WEBHOOK_SECRET", "")
ZINWE_RAZORPAY_ENABLED = env_bool("ZINWE_RAZORPAY_ENABLED", True)
ZINWE_RAZORPAY_ALLOW_TEST = env_bool("ZINWE_RAZORPAY_ALLOW_TEST", False)
# Web push (z_devices/web_push.py): browser notifications with the dashboard closed. On only when all three are set;
# unset, the API says so and the open dashboard's poll works as before. The public key goes to the browser; the private
# key never leaves the server. The subject is a mailto: or https: address the push services can reach us at.
WEBPUSH_VAPID_PUBLIC_KEY = env_str("WEBPUSH_VAPID_PUBLIC_KEY", "")
WEBPUSH_VAPID_PRIVATE_KEY = env_str("WEBPUSH_VAPID_PRIVATE_KEY", "")
WEBPUSH_VAPID_SUBJECT = env_str("WEBPUSH_VAPID_SUBJECT", "")
# Website lists (z_devices/blocklists.py): where the weekly rebuild publishes, outside the release. Set on the servers
# only; unset, the lists are the files in this release and rebuild_blocklists --publish refuses to run.
BLOCKLIST_DIR = env_str("ZINWE_BLOCKLIST_DIR", "")
# Project documentation (admin's Documentation tab): rendered pages that deploy.ps1 uploads. They are in no repo, and
# only staff can read them. Set on the servers only.
DOCS_DIR = env_str("ZINWE_DOCS_DIR", "")
# Shared quotes (z_auth.quotes): the PDF emailed to the owner and the public /quote/<token> page.
ZINWE_QUOTE_VALID_DAYS = 15
# The internal admin app, for links in team emails (support tickets).
# The built website (zinwe-frontend dist/index.html), used to pre-render /blog pages (z_blog/prerender.py).
ZINWE_FRONTEND_INDEX = env_str("ZINWE_FRONTEND_INDEX", str(BASE_DIR.parent / "zinwe-frontend" / "dist" / "index.html"))
# robots.txt / sitemap.xml (z_main.seo): only the production website is open to search engines. The deploy sets
# this from the flavour's NOINDEX (prod: True); locally and on dev every host answers "Disallow: /".
ZINWE_SEARCH_INDEXING = env_bool("ZINWE_SEARCH_INDEXING", False)
ZINWE_ADMIN_URL = env_str("ZINWE_ADMIN_URL", "http://localhost:5174").rstrip("/")
# Renewal reminders (z_auth.renewals): days before a paid plan ends, each sent once per period.
ZINWE_RENEWAL_REMINDER_DAYS = (7, 1)
# "How are we doing?" emails (z_auth.feedback_requests): first ask after N days, then at most every M days.
ZINWE_FEEDBACK_REQUEST_AFTER_DAYS = 14
ZINWE_FEEDBACK_REQUEST_EVERY_DAYS = 90
# Early access now starts on Free forever (no time-limited trial since v1.2).
ZINWE_EARLY_ACCESS_TRIAL_DAYS = 0
# Agent heartbeat cadence; a device is "offline" after 3 missed beats.
# Fictional email domains of demo accounts (z_main/demo.py, manage.py seed_demo_company): mail to them
# is never delivered and they're left out of the admin dashboard's numbers.
ZINWE_DEMO_EMAIL_DOMAINS = env_list("ZINWE_DEMO_EMAIL_DOMAINS", "kitecrestdigital.com")
# v1.7 BE-03 (core §4.1.1): a fixed sign-in code for an app-store reviewer, `email:code` pairs, comma separated, at
# most 2. Unset (the default on every flavour) = off. Only emails on a ZINWE_DEMO_EMAIL_DOMAINS domain count; any
# other entry is ignored and logged once (z_apps.review). The lead sets it on prod only for a store review.
ZINWE_REVIEW_LOGINS = env_str("ZINWE_REVIEW_LOGINS", "")
# v1.7 BE-03 (core §4.5, LEGAL-06): the member notice version phones and the member web must accept. Bump it when the
# notice changes: every member session on an older version is asked again ("We updated our terms") at its next call.
# The first value is the notice version the Windows app shows today (core §4.5): ConsentNotice.BaseVersion.
# v2.0 (specs/v20.md V14): the lead sets the new notice date in env at R4; z_main/checks.py refuses a non-date and
# warns on an empty value (which would turn the member consent gate off).
ZINWE_MEMBER_CONSENT_VERSION = env_str("ZINWE_MEMBER_CONSENT_VERSION", "2026-10-22")
# Member sign-in codes are emailed from a background thread, so an eligible member's step 1 answers as fast as any
# other email (z_apps.services._start_send). Tests set this to send in the request.
ZINWE_MEMBER_CODE_INLINE = False
# The owner's emailed codes (sign-up, sign-in, password reset) go out the same way (z_auth.services._start_code_send),
# so an existing account's request answers as fast as an unknown email's. The test run sends them in the request,
# so tests can read mail.outbox; the thread path has its own tests.
ZINWE_OWNER_CODE_INLINE = sys.argv[1:2] == ["test"]

# --- v1.7 BE-01 live updates channel (z_live, contract core.md §3, §7.1, §9) --------------------------------------
# Global switch: False -> the ticket answers `server_off` and nothing is written to the outbox.
ZINWE_LIVE_ENABLED = env_bool("ZINWE_LIVE_ENABLED", True)
# Companies without their own switch row: "on" or "off" (core §7.2: off for the first prod release, on for dev and
# local, set by the flavour env / start-local-env; then on for all).
ZINWE_LIVE_DEFAULT = env_str("ZINWE_LIVE_DEFAULT", "off").strip().lower()
# The live process's port (local 8200; servers: API port + 200, set by zinwe-server.sh).
ZINWE_LIVE_PORT = int(env_str("ZINWE_LIVE_PORT", "8200") or 8200)
# Base URL the ticket hands out for /live/ws and /live/poll when set (local dev); else the request's host.
ZINWE_LIVE_PUBLIC_URL = env_str("ZINWE_LIVE_PUBLIC_URL", "").rstrip("/")
# How long missed events are kept for a sleeping client (core Q5: 48 h).
ZINWE_LIVE_RETENTION_HOURS = int(env_str("ZINWE_LIVE_RETENTION_HOURS", "48") or 48)
# Chrome extension ids allowed as an Origin (`chrome-extension://<id>`), empty until v1.9 (F-05e).
ZINWE_LIVE_EXTENSION_IDS = env_list("ZINWE_LIVE_EXTENSION_IDS", "")
# emit's per-process switch cache (core §7.1: 60 s); 0 in the test run so a flipped switch counts at once.
ZINWE_LIVE_SWITCH_CACHE_S = 0 if sys.argv[1:2] == ["test"] else 60
# The privacy guard and the "inside a transaction" rule raise in the test run (core §3.14); elsewhere they log and the
# offending row is dropped.
ZINWE_LIVE_STRICT = sys.argv[1:2] == ["test"]

# --- v1.9 BE-08 Secret cards (z_notes.crypto, specs/v19.md §4.3, S2) ----------------------------------------------------
# The key-encryption keys file (`{"active": "k1", "keys": {...}}`): on a server shared/keys/secret-keks.json
# (0640 root:zinwe, never in a release folder or a backup), written by the owner's deploy step. Unset outside DEBUG =
# Secret cards answer 503 secrets_off (never plain text). Local dev: .secret-keks.json in this folder, made by
# `manage.py secret_keys init-dev` (gitignored). Never read or print the file's contents.
ZINWE_SECRET_KEKS_FILE = env_str("ZINWE_SECRET_KEKS_FILE", "") or (str(BASE_DIR / ".secret-keks.json") if DEBUG else "")

# --- v1.7 BE-04 phone push (z_apps.push, contract core.md §5, §9) --------------------------------------------------
# Firebase Cloud Messaging HTTP v1. Off until both are set (the deploy's `fcm` step uploads the service account file
# and sets them; never in a repo). Off = `enabled: false` in PushSettings, nothing is sent, the apps rely on the live
# channel. The owner's Firebase project per flavour (core Q4).
ZINWE_FCM_PROJECT_ID = env_str("ZINWE_FCM_PROJECT_ID", "")
ZINWE_FCM_SERVICE_ACCOUNT_FILE = env_str("ZINWE_FCM_SERVICE_ACCOUNT_FILE", "")
# Which sender: "" = the FCM HTTP v1 sender when configured; "stub" = the in-memory stub (tests, local runs).
ZINWE_FCM_SENDER = env_str("ZINWE_FCM_SENDER", "")
# The stub is honoured only with DEBUG or in the test run; anywhere else "stub" is ignored (push off) and logged.
ZINWE_FCM_STUB_ALLOWED = DEBUG or sys.argv[1:2] == ["test"]
# Phone pushes go out after commit on a bounded queue (8 sender threads, like web push's 8 at once); the test run
# sends them in the request.
ZINWE_PHONE_PUSH_INLINE = sys.argv[1:2] == ["test"]

# --- v1.9 BE-09 AI voice (z_voice, specs/v19.md §8, §13) -------------------------------------------------------------
# Master switch: off -> cloud voice to text answers 403 `ai_voice_off` and voice commands read with the rules only
# (voice on the device always works).
ZINWE_AI_VOICE_ENABLED = env_bool("ZINWE_AI_VOICE_ENABLED", False)
# The speech provider: "google" | "fake" | "off". Google Speech-to-Text v2 needs all four names below (the deploy's
# `stt` step uploads the service account file into shared/; never in a repo, never read by an agent).
ZINWE_STT_PROVIDER = env_str("ZINWE_STT_PROVIDER", "off")
ZINWE_STT_GOOGLE_PROJECT = env_str("ZINWE_STT_GOOGLE_PROJECT", "")
ZINWE_STT_GOOGLE_LOCATION = env_str("ZINWE_STT_GOOGLE_LOCATION", "global")
ZINWE_STT_GOOGLE_MODEL = env_str("ZINWE_STT_GOOGLE_MODEL", "")
ZINWE_STT_GOOGLE_CREDENTIALS_FILE = env_str("ZINWE_STT_GOOGLE_CREDENTIALS_FILE", "")
# The fake provider is honoured only with DEBUG or in the test run (like the FCM stub).
ZINWE_STT_FAKE_ALLOWED = DEBUG or sys.argv[1:2] == ["test"]
# Voice commands (VOICE-03, specs/v19.md §8.3, V12, Q19): a low rules read goes to this Anthropic model (key:
# ANTHROPIC_API_KEY above) while ZINWE_AI_VOICE_ENABLED is on; a cheaper model only on the owner's word.
ZINWE_VOICE_MODEL = env_str("ZINWE_VOICE_MODEL", "claude-opus-5-5")

# --- v1.7 BE-07 minimum app version (z_apps.versions, core §6) -------------------------------------------------------
# The rules' per-process cache (core §6: 60 s); 0 in the test run so a saved rule counts at once.
ZINWE_APP_VERSION_CACHE_S = 0 if sys.argv[1:2] == ["test"] else 60

# --- v1.8 BE-05 Google Drive (z_drive, spec v18 §3.3, §3.4, §5) ------------------------------------------------------
# Drive is OFF unless the client id, secret, redirect URI and token key are all set (fail closed): every Drive route
# then answers 503 `drive_off` and the callback redirects with `drive_error=off`. Scope: openid email drive.file only.
ZINWE_DRIVE_ENABLED = env_bool("ZINWE_DRIVE_ENABLED", True)
# The same Google Cloud project and OAuth client as Google sign-in unless set apart.
ZINWE_DRIVE_CLIENT_ID = env_str("ZINWE_DRIVE_CLIENT_ID", GOOGLE_OAUTH_CLIENT_ID)
ZINWE_DRIVE_CLIENT_SECRET = env_str("ZINWE_DRIVE_CLIENT_SECRET", GOOGLE_OAUTH_CLIENT_SECRET)
# Exact, per flavour: https://<portal host>/api/drive/callback/ (local: http://localhost:5173/api/drive/callback/).
ZINWE_DRIVE_REDIRECT_URI = env_str("ZINWE_DRIVE_REDIRECT_URI", "")
# "k2:<base64 32 bytes>,k1:<base64 32 bytes>": the first key writes, every key reads (z_drive.crypto). Per flavour,
# set with `zinwe-server set-env` (stdin), never committed, never printed, never in the backups.
ZINWE_DRIVE_TOKEN_KEYS = env_str("ZINWE_DRIVE_TOKEN_KEYS", "")
# Browser origins whose uploads Google may accept on a server-made session (portal + local dev; v18 §3.6).
ZINWE_DRIVE_UPLOAD_ORIGINS = env_list("ZINWE_DRIVE_UPLOAD_ORIGINS", "")
ZINWE_DRIVE_ROOT_NAME = env_str("ZINWE_DRIVE_ROOT_NAME", "Zinwe")
# Where the callback sends the owner back to (the dashboard's Storage page). Defaults to this site.
ZINWE_PORTAL_URL = env_str("ZINWE_PORTAL_URL", ZINWE_APP_URL).rstrip("/")
# Google Picker for owners (Should, v18 §3.9.1): public values, restricted by origin at Google. Unset = no Picker.
ZINWE_GOOGLE_PICKER_API_KEY = env_str("ZINWE_GOOGLE_PICKER_API_KEY", "")
ZINWE_GOOGLE_APP_ID = env_str("ZINWE_GOOGLE_APP_ID", "")
# Every Google call times out after this many seconds (v18 §5).
ZINWE_DRIVE_HTTP_TIMEOUT = 10
# v1.8 FILE-04 (spec v18 §3.7.3): the relay asks this API over loopback for a Drive download
# (`POST /api/internal/drive/open/`, header `X-Zinwe-Internal`). Empty key = the broker refuses every call (403).
# Per flavour, set with `zinwe-server set-env` (stdin) for the API and the relay units; never committed or printed.
ZINWE_INTERNAL_KEY = env_str("ZINWE_INTERNAL_KEY", "")
# e.g. http://127.0.0.1:8000: its host joins ALLOWED_HOSTS so the relay's loopback call passes the Host check.
ZINWE_API_INTERNAL_URL = env_str("ZINWE_API_INTERNAL_URL", "").rstrip("/")
_internal_host = urlparse(ZINWE_API_INTERNAL_URL).hostname if ZINWE_API_INTERNAL_URL else None
if _internal_host and _internal_host not in ALLOWED_HOSTS and "*" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_internal_host)
# Relay Drive downloads: bytes per company per day are logged; above this a warning line goes to the jobs log.
ZINWE_DRIVE_RELAY_ALERT_BYTES = 50 * 1024 ** 3

ZINWE_DEVICE_HEARTBEAT_SECONDS = 60
ZINWE_DEVICE_OFFLINE_AFTER_SECONDS = 3 * ZINWE_DEVICE_HEARTBEAT_SECONDS
# Where members download the Windows agent; included in the invite email when a member is added.
# Defaults to this environment's own site (ZINWE_APP_URL), so a test site never links to production (J6-01).
ZINWE_AGENT_DOWNLOAD_URL = env_str("ZINWE_AGENT_DOWNLOAD_URL", "") or f"{ZINWE_APP_URL}/download/ZinweAgent.msi"
# Forced upgrade (M12): the minimum agent version allowed to keep working. An agent
# reporting an older version gets `update_required` + the download link on heartbeat,
# and pauses the employee's work until it's updated. Empty = no minimum (nothing forced).
ZINWE_AGENT_MIN_VERSION = env_str("ZINWE_AGENT_MIN_VERSION", "")

# Dashboard notification bars set per environment (optional): a JSON array of
# {id, kind: "version"|"offer"|"discount"|"news"|"maintenance", title, body?, cta_label?, cta_href?, dismissible?}.
# The usual way to push a bar is the admin app's Announcements page (z_auth.Announcement rows, with
# placement / audience / schedule). The "upgrade" bar is derived live from the owner's plan.
# z_auth.announcements validates and drops malformed entries.
ZINWE_ANNOUNCEMENTS = env_json_list("ZINWE_ANNOUNCEMENTS")

# Manual payments (no gateway yet). Shown to owners on the subscribe page.
# Local defaults are PLACEHOLDERS: set the real values in .env.
# PaymentInstructions (portal-v1 §3.7). Real values live in the env only, never in code;
# an empty paypal_url hides the PayPal option (it's for payments from outside India).
ZINWE_PAYMENT_INSTRUCTIONS = {
    "upi_id": env_str("ZINWE_PAYMENT_UPI_ID", ""),
    "payee_name": env_str("ZINWE_PAYMENT_PAYEE_NAME", "SKYTECHNO"),
    "bank_name": env_str("ZINWE_PAYMENT_BANK_NAME", ""),
    "account_type": env_str("ZINWE_PAYMENT_ACCOUNT_TYPE", ""),
    "account_number": env_str("ZINWE_PAYMENT_ACCOUNT_NUMBER", ""),
    "ifsc": env_str("ZINWE_PAYMENT_IFSC", ""),
    "paypal_url": env_str("ZINWE_PAYMENT_PAYPAL_URL", ""),
    "note": env_str("ZINWE_PAYMENT_NOTE", "Use your company name as the payment reference."),
}
# Logo at the top of every HTML email. Owner rule (2026-10-22): always the official logo, so the default is the
# hosted file on the live site (a transparent PNG, 4x the display size). Mail apps that block images show the
# styled alt text instead (orange "Zinwe"); set ZINWE_EMAIL_LOGO_URL=text to send the text wordmark only.
# Never attach it inline: Gmail accepted and then silently dropped those emails (2026-10-11).
ZINWE_EMAIL_LOGO_URL = env_str("ZINWE_EMAIL_LOGO_URL", "https://zinwe.io/brand/zinwe-logo-96.png")
if ZINWE_EMAIL_LOGO_URL.strip().lower() in {"text", "none", "off"}:
    ZINWE_EMAIL_LOGO_URL = ""
# The sender's postal address in the footer of marketing emails (the series newsletter).
ZINWE_POSTAL_ADDRESS = env_str("ZINWE_POSTAL_ADDRESS", "SKYTECHNO, New Delhi, India")
ZINWE_PAYMENT_PROOF_MAX_BYTES = 5 * 1024 * 1024
ZINWE_ISSUE_SCREENSHOT_MAX_BYTES = 5 * 1024 * 1024

# --- Logging ----------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    # v1.8 (spec v18 §3.4): Google tokens, OAuth codes and upload session ids are replaced with [redacted]; a record is
    # never dropped. z_drive.apps puts the same filter on the root logger and redacts every record as it is made
    # (loggers and handlers set up later too, e.g. uvicorn's access log). No "root" entry here: dictConfig would remove
    # the root logger's handlers.
    "filters": {"redact": {"()": "z_drive.logredact.RedactFilter"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler", "filters": ["redact"]},
        # FR-37: each unhandled 500 also becomes an "error" row on the admin's Logs page (rate-limited, never raises).
        "ops_errors": {"class": "z_analytics.error_log.OpsErrorHandler", "level": "ERROR", "filters": ["redact"]},
    },
    "loggers": {
        "zinwe": {"handlers": ["console"], "level": "INFO" if DEBUG else "WARNING"},
        # Without this, 500 tracebacks are dropped when DEBUG=False (Django only
        # logs to console in DEBUG). On servers they land in the systemd journal.
        "django.request": {"handlers": ["console", "ops_errors"], "level": "ERROR", "propagate": False},
    },
}

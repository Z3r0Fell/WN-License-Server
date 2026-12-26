"""Runtime settings: MongoDB-backed key/value store with env fallback.

Lets admins edit secrets (webhook signing keys, email creds, branding URLs)
from the /admin/settings UI without editing .env or restarting the server.

Read precedence:  DB value (if non-empty)  ->  os.environ  ->  default

Values are cached in-process for fast sync access. The cache is refreshed
on startup and after every write.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from db import db, now_iso

logger = logging.getLogger("watchnexus.settings")

# Settings keys the UI exposes. Anything not listed here is rejected on PUT.
EDITABLE_KEYS: dict[str, dict] = {
    # ---- Webhooks ----
    "STRIPE_WEBHOOK_SECRET":       {"category": "webhooks", "secret": True,
                                     "label": "Stripe webhook secret",
                                     "help": "From Stripe Dashboard \u2192 Developers \u2192 Webhooks. Starts with whsec_"},
    # ---- Stripe ----
    "STRIPE_SECRET_KEY":           {"category": "stripe", "secret": True,
                                     "label": "Stripe secret key",
                                     "help": "From Stripe Dashboard \u2192 Developers \u2192 API keys. Starts with sk_"},
    "STRIPE_PUBLISHABLE_KEY":      {"category": "stripe", "secret": False,
                                     "label": "Stripe publishable key",
                                     "help": "From Stripe Dashboard \u2192 Developers \u2192 API keys. Starts with pk_"},
    # ---- PayPal ----
    "PAYPAL_CLIENT_ID":            {"category": "paypal", "secret": False,
                                     "label": "PayPal client ID",
                                     "help": "developer.paypal.com → Apps & Credentials → your REST app."},
    "PAYPAL_CLIENT_SECRET":        {"category": "paypal", "secret": True,
                                     "label": "PayPal client secret",
                                     "help": "Secret of the same REST app."},
    "PAYPAL_MODE":                 {"category": "paypal", "secret": False,
                                     "label": "PayPal mode",
                                     "help": "sandbox (default) or live. Use the matching app's credentials."},
    "PAYPAL_WEBHOOK_ID":           {"category": "paypal", "secret": False,
                                     "label": "PayPal webhook ID",
                                     "help": "ID of the webhook pointing at /api/webhooks/paypal (events CHECKOUT.ORDER.APPROVED, PAYMENT.CAPTURE.COMPLETED). Lets payments complete even if the buyer closes the tab."},
    # ---- Email ----
    "EMAIL_FROM":                  {"category": "email", "secret": False,
                                     "label": "From address",
                                     "help": "e.g. licenses@watchnexus.ca"},
    "EMAIL_FROM_NAME":             {"category": "email", "secret": False,
                                     "label": "From name",
                                     "help": "Display name in the email From header."},
    "SENDGRID_API_KEY":            {"category": "email", "secret": True,
                                     "label": "SendGrid API key",
                                     "help": "Starts with SG. Leave blank if using SMTP instead."},
    "SMTP_HOST":                   {"category": "email", "secret": False,
                                     "label": "SMTP host",
                                     "help": "e.g. smtp.postmarkapp.com"},
    "SMTP_PORT":                   {"category": "email", "secret": False,
                                     "label": "SMTP port",
                                     "help": "587 (STARTTLS) or 465 (SSL)"},
    "SMTP_USERNAME":               {"category": "email", "secret": False,
                                     "label": "SMTP username", "help": ""},
    "SMTP_PASSWORD":               {"category": "email", "secret": True,
                                     "label": "SMTP password", "help": ""},
    "SMTP_USE_TLS":                {"category": "email", "secret": False,
                                     "label": "Use STARTTLS",
                                     "help": "true / false. Ignored when port is 465 (always SSL)."},
    # ---- Branding / URLs ----
    "APP_PUBLIC_URL":              {"category": "branding", "secret": False,
                                     "label": "Admin / API public URL",
                                     "help": "e.g. https://licenses.watchnexus.ca"},
    "CUSTOMER_PORTAL_URL":         {"category": "branding", "secret": False,
                                     "label": "Customer portal URL",
                                     "help": "e.g. https://techhub.watchnexus.ca - used in emails and Open portal links"},
    "EMAIL_FROM_BRAND":            {"category": "branding", "secret": False,
                                     "label": "Brand name (used in emails)",
                                     "help": "Defaults to EMAIL_FROM_NAME if blank."},
    # ---- Security ----
    "ADMIN_LOGIN_IP_ALLOWLIST":    {"category": "security", "secret": False,
                                     "label": "Admin login IP allowlist",
                                     "help": "Comma-separated IPs or CIDR ranges allowed to call /api/admin/login. Leave blank to allow all. IPv4 + IPv6 supported. Example: 203.0.113.5, 198.51.100.0/24"},
    # ---- Checkout (in-house purchase portal) ----
    "CHECKOUT_PAYMENT_EMAIL":      {"category": "checkout", "secret": False,
                                     "label": "Checkout payment email",
                                     "help": "Address buyers pay to (e-transfer / PayPal). Shown on the checkout page. e.g. admin@watchnexus.ca"},
    "CHECKOUT_PAYMENT_METHODS":    {"category": "checkout", "secret": False,
                                     "label": "Accepted payment methods",
                                     "help": "Free text, e.g. 'Interac e-Transfer (Canada) or PayPal'."},
    "CHECKOUT_PAYMENT_INSTRUCTIONS": {"category": "checkout", "secret": False,
                                     "label": "Payment instructions",
                                     "help": "Step-by-step instructions shown to the buyer after placing an order."},
    "CHECKOUT_PRO_PRICE_CAD":      {"category": "checkout", "secret": False,
                                     "label": "Pro price (CAD, one-time)",
                                     "help": "Shown on the checkout page and recorded on orders. Default 35."},
    "CHECKOUT_ULTRA_PRICE_CAD":    {"category": "checkout", "secret": False,
                                     "label": "Ultra price (CAD, one-time)",
                                     "help": "Shown on the checkout page and recorded on orders. Default 60."},
    # ---- Updates (update-channel manifest served by /api/updates/manifest) ----
    "UPDATES_LATEST_VERSION":      {"category": "updates", "secret": False,
                                     "label": "Latest version",
                                     "help": "e.g. 1.0.1. The client shows an update when this exceeds its own version."},
    "UPDATES_RELEASE_DATE":        {"category": "updates", "secret": False,
                                     "label": "Release date",
                                     "help": "ISO date, e.g. 2026-08-09."},
    "UPDATES_RELEASE_NOTES":       {"category": "updates", "secret": False,
                                     "label": "Release notes",
                                     "help": "Short summary shown in the update banner."},
    "UPDATES_CHANGELOG":           {"category": "updates", "secret": False,
                                     "label": "Changelog URL",
                                     "help": "Link to the full changelog."},
    "UPDATES_DOWNLOAD_URL":        {"category": "updates", "secret": False,
                                     "label": "Download URL",
                                     "help": "Where users get the new build. Empty = the GitHub Releases page."},
    "UPDATES_SIZE_MB":             {"category": "updates", "secret": False,
                                     "label": "Download size (MB)",
                                     "help": "Approximate installer size for the update banner."},
    "UPDATES_MANDATORY":           {"category": "updates", "secret": False,
                                     "label": "Mandatory update",
                                     "help": "true forces the update banner for all older versions."},
    "UPDATES_MIN_VERSION":         {"category": "updates", "secret": False,
                                     "label": "Minimum version",
                                     "help": "Oldest version that can update directly. Default 1.0.0."},
}

_cache: dict[str, str] = {}
_lock = asyncio.Lock()


def _norm(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def get(key: str, default: str = "") -> str:
    """Sync getter. Reads from cache, then env, then default. Non-empty wins."""
    cached = _cache.get(key)
    if cached not in (None, ""):
        return cached
    envv = _norm(os.environ.get(key))
    if envv:
        return envv
    return default


def get_bool(key: str, default: bool = False) -> bool:
    v = get(key, "").lower()
    if v in ("1", "true", "yes", "on"):  # explicit set
        return True
    if v in ("0", "false", "no", "off"):
        return False
    return default


def get_int(key: str, default: int = 0) -> int:
    try:
        return int(get(key, str(default)))
    except (TypeError, ValueError):
        return default


async def refresh_cache(quiet: bool = False) -> None:
    """Reload all editable settings from MongoDB into the cache.

    Builds the new map first and swaps it in, so readers never see a half-empty cache."""
    async with _lock:
        fresh: dict[str, str] = {}
        async for doc in db.settings.find({}, {"_id": 0}):
            key = doc.get("key")
            if key in EDITABLE_KEYS:
                fresh[key] = _norm(doc.get("value"))
        _cache.clear()
        _cache.update(fresh)
        if not quiet:
            logger.info(f"runtime_settings cache loaded: {len(_cache)} key(s)")


REFRESH_SECONDS = 15


async def refresh_loop(interval: float = REFRESH_SECONDS) -> None:
    """Keep every worker's cache in step with MongoDB.

    The server runs several uvicorn workers, each with its own cache; a save in the admin
    UI only refreshed the worker that handled it, so e.g. a new Stripe webhook secret was
    seen by only some requests until a restart."""
    while True:
        await asyncio.sleep(interval)
        try:
            await refresh_cache(quiet=True)
        except Exception as e:  # noqa: BLE001 - never let the loop die
            logger.warning(f"runtime_settings refresh failed: {e}")


async def set_many(updates: dict[str, str], actor_email: str | None = None) -> None:
    """Upsert multiple settings atomically (per-key writes). Unknown keys ignored."""
    ts = now_iso()
    for key, raw in updates.items():
        if key not in EDITABLE_KEYS:
            continue
        value = _norm(raw)
        await db.settings.update_one(
            {"key": key},
            {"$set": {"key": key, "value": value, "updated_at": ts,
                      "updated_by": actor_email}},
            upsert=True,
        )
    await refresh_cache()


def public_view() -> dict[str, dict]:
    """Return all editable settings shaped for the admin UI.
    Secrets are returned as `{ has_value: bool, masked: 'wnk_\u2026abcd' or '' }`
    so the raw value never leaves the server."""
    out = {}
    for key, meta in EDITABLE_KEYS.items():
        raw = _cache.get(key) or _norm(os.environ.get(key))
        if meta.get("secret"):
            display = ""
            if raw:
                if len(raw) > 12:
                    display = raw[:4] + "\u2026" + raw[-4:]
                else:
                    display = "\u2022" * len(raw)
            out[key] = {
                "category": meta["category"],
                "label": meta["label"],
                "help": meta["help"],
                "secret": True,
                "has_value": bool(raw),
                "source": "db" if _cache.get(key) else ("env" if raw else "unset"),
                "masked": display,
            }
        else:
            out[key] = {
                "category": meta["category"],
                "label": meta["label"],
                "help": meta["help"],
                "secret": False,
                "value": raw,
                "source": "db" if _cache.get(key) else ("env" if raw else "unset"),
            }
    return out

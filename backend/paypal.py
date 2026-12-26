"""PayPal Checkout (Orders v2, server-side redirect flow).

Flow: create a PayPal order for one of our pending orders -> buyer approves on PayPal ->
back on /checkout we capture it (or the PayPal webhook does, if the buyer never comes back)
-> amount/currency/reference verified -> the normal _fulfill_order path issues the serial.

Configured from Admin -> Settings (category "paypal"): PAYPAL_CLIENT_ID,
PAYPAL_CLIENT_SECRET, PAYPAL_MODE (sandbox|live), PAYPAL_WEBHOOK_ID.
PAYPAL_API_BASE (env only) overrides the API host for tests.
"""
import asyncio
import os
import time
from typing import Optional

import requests

import runtime_settings

_token: dict = {"value": None, "exp": 0.0, "key": None}


class PayPalError(Exception):
    def __init__(self, status: int, message: str, issue: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.issue = issue


def mode() -> str:
    m = runtime_settings.get("PAYPAL_MODE", "sandbox").strip().lower()
    return "live" if m == "live" else "sandbox"


def api_base() -> str:
    override = os.environ.get("PAYPAL_API_BASE", "").strip()
    if override:
        return override.rstrip("/")
    return "https://api-m.paypal.com" if mode() == "live" else "https://api-m.sandbox.paypal.com"


def enabled() -> bool:
    return bool(runtime_settings.get("PAYPAL_CLIENT_ID") and runtime_settings.get("PAYPAL_CLIENT_SECRET"))


def _issue(body: dict) -> Optional[str]:
    details = body.get("details") or []
    return (details[0].get("issue") if details and isinstance(details[0], dict) else None) or body.get("name")


def _access_token() -> str:
    cid = runtime_settings.get("PAYPAL_CLIENT_ID")
    secret = runtime_settings.get("PAYPAL_CLIENT_SECRET")
    if not cid or not secret:
        raise PayPalError(503, "PayPal is not configured yet")
    cache_key = f"{api_base()}|{cid}"
    if _token["value"] and _token["key"] == cache_key and time.time() < _token["exp"] - 60:
        return _token["value"]
    r = requests.post(f"{api_base()}/v1/oauth2/token", auth=(cid, secret),
                      data={"grant_type": "client_credentials"}, timeout=20)
    if r.status_code != 200:
        raise PayPalError(502, f"PayPal authentication failed (HTTP {r.status_code})")
    body = r.json()
    _token.update(value=body["access_token"], exp=time.time() + int(body.get("expires_in", 300)), key=cache_key)
    return _token["value"]


def _call(method: str, path: str, json_body: Optional[dict] = None, request_id: Optional[str] = None) -> dict:
    headers = {"Authorization": f"Bearer {_access_token()}", "Content-Type": "application/json",
               "Prefer": "return=representation"}
    if request_id:
        headers["PayPal-Request-Id"] = request_id
    r = requests.request(method, f"{api_base()}{path}", json=json_body, headers=headers, timeout=30)
    try:
        body = r.json() if r.content else {}
    except ValueError:
        body = {}
    if r.status_code >= 400:
        raise PayPalError(r.status_code, body.get("message") or f"PayPal error {r.status_code}", _issue(body))
    return body


async def create_order(order: dict, return_url: str, cancel_url: str) -> dict:
    """Create the PayPal order for one of our orders. Returns {id, approve_url}."""
    value = f"{float(order['price_cad']):.2f}"
    payload = {
        "intent": "CAPTURE",
        "purchase_units": [{
            "reference_id": order["reference"],
            "custom_id": order["reference"],
            "invoice_id": order["reference"],
            "description": order.get("plan_name", "WatchNexus license"),
            "amount": {"currency_code": "CAD", "value": value},
        }],
        "payment_source": {"paypal": {"experience_context": {
            "brand_name": "WatchNexus",
            "shipping_preference": "NO_SHIPPING",
            "user_action": "PAY_NOW",
            "return_url": return_url,
            "cancel_url": cancel_url,
        }}},
    }
    body = await asyncio.to_thread(_call, "POST", "/v2/checkout/orders", payload,
                                   f"create-{order['reference']}-{value}")
    link = next((l["href"] for l in body.get("links", []) if l.get("rel") in ("payer-action", "approve")), None)
    if not body.get("id") or not link:
        raise PayPalError(502, "PayPal did not return an approval link")
    return {"id": body["id"], "approve_url": link}


async def get_order(paypal_order_id: str) -> dict:
    return await asyncio.to_thread(_call, "GET", f"/v2/checkout/orders/{paypal_order_id}")


async def capture_order(paypal_order_id: str) -> dict:
    """Capture an approved PayPal order (idempotent: an already-captured order is fetched)."""
    try:
        return await asyncio.to_thread(_call, "POST", f"/v2/checkout/orders/{paypal_order_id}/capture", {},
                                       f"capture-{paypal_order_id}")
    except PayPalError as e:
        if e.issue == "ORDER_ALREADY_CAPTURED":
            return await get_order(paypal_order_id)
        raise


def completed_capture(pp_order: dict) -> Optional[dict]:
    """The completed capture of a PayPal order, with its reference, or None."""
    if pp_order.get("status") != "COMPLETED":
        return None
    for unit in pp_order.get("purchase_units") or []:
        for cap in ((unit.get("payments") or {}).get("captures") or []):
            if cap.get("status") == "COMPLETED":
                return {"reference": unit.get("custom_id") or unit.get("reference_id") or cap.get("custom_id"),
                        "amount": (cap.get("amount") or {}).get("value"),
                        "currency": (cap.get("amount") or {}).get("currency_code"),
                        "capture_id": cap.get("id")}
    return None


def amount_matches(capture: dict, order: dict) -> bool:
    try:
        return capture.get("currency") == "CAD" and \
            round(float(capture.get("amount")), 2) == round(float(order["price_cad"]), 2)
    except (TypeError, ValueError):
        return False


async def verify_webhook(headers, event: dict) -> bool:
    """Ask PayPal whether a webhook delivery is genuine (needs PAYPAL_WEBHOOK_ID)."""
    webhook_id = runtime_settings.get("PAYPAL_WEBHOOK_ID")
    if not webhook_id:
        return False
    payload = {
        "auth_algo": headers.get("paypal-auth-algo"),
        "cert_url": headers.get("paypal-cert-url"),
        "transmission_id": headers.get("paypal-transmission-id"),
        "transmission_sig": headers.get("paypal-transmission-sig"),
        "transmission_time": headers.get("paypal-transmission-time"),
        "webhook_id": webhook_id,
        "webhook_event": event,
    }
    if not all(payload.values()):
        return False
    try:
        body = await asyncio.to_thread(_call, "POST", "/v1/notifications/verify-webhook-signature", payload)
    except PayPalError:
        return False
    return body.get("verification_status") == "SUCCESS"

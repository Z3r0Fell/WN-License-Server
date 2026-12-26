"""Webhook receiver routes for Stripe."""
import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from audit import log as audit_log
from db import db, now_iso
from email_sender import render_purchase_email, send_email
import runtime_settings
from routers.subscriptions import _subscription_sync_licenses
from webhooks_sig import extract_email_stripe, verify_stripe

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = logging.getLogger("watchnexus.webhooks")


async def _store_event(provider: str, event_type: str, status: str,
                       raw_body: bytes, parsed: Any, error: str | None = None,
                       provider_event_id: str | None = None,
                       license_id: str | None = None) -> dict:
    doc = {
        "id": str(uuid.uuid4()),
        "provider": provider,
        "event_type": event_type,
        "status": status,
        "received_at": now_iso(),
        "raw": raw_body.decode("utf-8", errors="replace"),
        "parsed": parsed if isinstance(parsed, dict) else None,
        "error": error,
        "provider_event_id": provider_event_id,
        "license_id": license_id,
    }
    await db.webhook_events.insert_one(doc)
    return doc


async def _is_duplicate(provider: str, provider_event_id: str | None) -> bool:
    if not provider_event_id:
        return False
    existing = await db.webhook_events.find_one(
        {"provider": provider, "provider_event_id": provider_event_id, "status": "processed"})
    return existing is not None


async def _provision_subscription(email: str | None, product_slug_hint: str | None,
                                   plan: str = "standard", source: str = "webhook",
                                   provider_sub_id: str | None = None,
                                   billing_period: str = "monthly",
                                   price: float = 0,
                                   currency: str = "USD",
                                   expected_amount_cents: int | None = None) -> str | None:
    """Create or update a subscription from a webhook event."""
    if not email:
        return None
    product = None
    if product_slug_hint:
        product = await db.products.find_one({"slug": product_slug_hint}, {"_id": 0})
    if not product:
        product = await db.products.find_one({}, {"_id": 0}, sort=[("created_at", 1)])
    if not product:
        return None

    plan_slug = f"{source}-{plan}"
    sub_plan = await db.subscription_plans.find_one({"slug": plan_slug}, {"_id": 0})
    if not sub_plan:
        pid = str(uuid.uuid4())
        sub_plan = {
            "id": pid,
            "name": f"{product.get('name', product['slug'])} ({source})",
            "slug": plan_slug,
            "description": f"Auto-created from {source} webhook",
            "product_id": product["id"],
            "product_slug": product["slug"],
            "billing_options": [{"period": billing_period, "price": price, "currency": currency}],
            "features": [],
            "max_seats": product.get("max_seats_default", 1),
            "max_activations": None,
            "grace_days": 7,
            "trial_days": None,
            "status": "active",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        await db.subscription_plans.insert_one(sub_plan)

    customer = await db.customers.find_one({"email": email.lower()}, {"_id": 0})

    existing = None
    if provider_sub_id:
        existing = await db.subscriptions.find_one(
            {"payment_provider_subscription_id": provider_sub_id}, {"_id": 0})

    if existing:
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        period_map = {"monthly": 30, "yearly": 365, "quarterly": 90}
        days = period_map.get(billing_period, 30)
        update = {
            "status": "active",
            "current_period_start": now.isoformat(),
            "current_period_end": (now + timedelta(days=days)).isoformat(),
            "price": price,
            "currency": currency,
            "billing_period": billing_period,
            "auto_renew": True,
            "updated_at": now_iso(),
        }
        await db.subscriptions.update_one({"id": existing["id"]}, {"$set": update})
        await _subscription_sync_licenses({**existing, **update})
        await audit_log("webhook", None, None, "subscription.renewed",
                        "subscription", existing["id"],
                        meta={"source": source, "provider_sub_id": provider_sub_id})
        return existing["id"]

    sid = str(uuid.uuid4())
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    period_map = {"monthly": 30, "yearly": 365, "quarterly": 90}
    days = period_map.get(billing_period, 30)
    doc = {
        "id": sid,
        "plan_id": sub_plan["id"],
        "plan_slug": sub_plan["slug"],
        "product_id": product["id"],
        "customer_email": email.lower(),
        "customer_id": customer["id"] if customer else None,
        "status": "active",
        "billing_period": billing_period,
        "price": price,
        "currency": currency,
        "seats": sub_plan.get("max_seats", 1),
        "current_period_start": now.isoformat(),
        "current_period_end": (now + timedelta(days=days)).isoformat(),
        "trial_start": None,
        "trial_end": None,
        "auto_renew": True,
        "canceled_at": None,
        "canceled_at_period_end": False,
        "cancellation_reason": None,
        "payment_provider": source,
        "payment_provider_subscription_id": provider_sub_id,
        "metadata": {},
        "notes": None,
        "source": source,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    from pymongo.errors import DuplicateKeyError
    try:
        await db.subscriptions.insert_one(doc)
    except DuplicateKeyError:
        # A concurrent event for the same Stripe subscription won the insert.
        dup = await db.subscriptions.find_one(
            {"payment_provider_subscription_id": provider_sub_id}, {"_id": 0})
        return dup["id"] if dup else None
    await audit_log("webhook", None, None, "subscription.created",
                    "subscription", sid,
                    meta={"source": source, "product": product["slug"],
                          "email": email, "billing_period": billing_period,
                          "price": price})

    from crypto_core import generate_license_key
    license_id = str(uuid.uuid4())
    key = generate_license_key(sub_plan.get("slug", "standard"))
    lic_doc = {
        "id": license_id,
        "key": key,
        "product_id": product["id"],
        "product_slug": product["slug"],
        "signing_method": "short",
        "fingerprint_mode": product["fingerprint_mode"],
        "customer_email": email.lower(),
        "customer_id": customer["id"] if customer else None,
        "plan": f"sub:{sub_plan['slug']}",
        "seats": sub_plan.get("max_seats", 1),
        "expires_at": doc["current_period_end"],
        "notes": None,
        "status": "active",
        "source": source,
        "subscription_id": sid,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    await db.licenses.insert_one(lic_doc)
    await audit_log("webhook", None, None, "subscription.license_created",
                    "license", license_id,
                    meta={"subscription_id": sid, "product": product["slug"]})

    try:
        portal_url = (runtime_settings.get("CUSTOMER_PORTAL_URL")
                      or runtime_settings.get("APP_PUBLIC_URL").rstrip("/") + "/portal")
        subject, html = render_purchase_email(
            customer_email=email,
            license_key=key,
            product_name=product.get("name") or product["slug"],
            plan=f"sub:{sub_plan['slug']}",
            seats=sub_plan.get("max_seats", 1),
            source=source,
            portal_url=portal_url,
        )
        result = send_email(email, subject, html)
        await audit_log("system", None, None, "email.subscription_confirmation",
                        "subscription", sid,
                        severity="info" if result.get("sent") else "warning",
                        meta={"to": email, "provider": result.get("provider"),
                              "sent": result.get("sent", False)})
    except Exception as e:
        logger.exception("subscription confirmation email failed")

    return sid


async def _provision_license(email: str | None, product_slug_hint: str | None,
                              plan: str = "standard", source: str = "webhook") -> str | None:
    """Create license tied to email + a product, then email the customer."""
    if not email:
        return None
    product = None
    if product_slug_hint:
        product = await db.products.find_one({"slug": product_slug_hint}, {"_id": 0})
    if not product:
        product = await db.products.find_one({}, {"_id": 0}, sort=[("created_at", 1)])
    if not product:
        return None
    from crypto_core import generate_license_key
    license_id = str(uuid.uuid4())
    key = generate_license_key(plan)
    customer = await db.customers.find_one({"email": email.lower()}, {"_id": 0})
    seats = product.get("max_seats_default", 1)
    doc = {
        "id": license_id,
        "key": key,
        "product_id": product["id"],
        "product_slug": product["slug"],
        "signing_method": "short",
        "fingerprint_mode": product["fingerprint_mode"],
        "customer_email": email.lower(),
        "customer_id": customer["id"] if customer else None,
        "plan": plan,
        "seats": seats,
        "expires_at": None,
        "notes": None,
        "status": "active",
        "source": source,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    await db.licenses.insert_one(doc)
    await audit_log("webhook", None, None, "license.create", "license", license_id,
                    meta={"product": product["slug"], "email": email, "source": source})

    # Fire-and-forget email
    try:
        portal_url = (runtime_settings.get("CUSTOMER_PORTAL_URL")
                      or runtime_settings.get("APP_PUBLIC_URL").rstrip("/") + "/portal")
        subject, html = render_purchase_email(
            customer_email=email,
            license_key=key,
            product_name=product.get("name") or product["slug"],
            plan=plan,
            seats=seats,
            source=source,
            portal_url=portal_url,
        )
        result = send_email(email, subject, html)
        await audit_log("system", None, None, "email.purchase_confirmation",
                        "license", license_id,
                        severity="info" if result.get("sent") else "warning",
                        meta={"to": email, "provider": result.get("provider"),
                              "sent": result.get("sent", False)})
    except Exception as e:
        logger.exception("purchase email render/send failed")
        await audit_log("system", None, None, "email.purchase_confirmation",
                        "license", license_id, severity="error", meta={"error": str(e)})

    return license_id


# ---------------- Stripe ----------------
@router.post("/stripe")
async def stripe(request: Request):
    body = await request.body()
    sig = request.headers.get("stripe-signature", "")
    secret = runtime_settings.get("STRIPE_WEBHOOK_SECRET")
    if not verify_stripe(body, sig, secret):
        await _store_event("stripe", "unknown", "signature_invalid", body, None,
                           error="signature mismatch or expired")
        raise HTTPException(401, "Invalid signature")
    try:
        payload = json.loads(body)
    except Exception as e:
        await _store_event("stripe", "unknown", "parse_error", body, None, error=str(e))
        raise HTTPException(400, "Invalid JSON")
    event_type = payload.get("type", "unknown")
    provider_event_id = payload.get("id")
    if await _is_duplicate("stripe", provider_event_id):
        await _store_event("stripe", event_type, "duplicate", body, payload,
                           provider_event_id=provider_event_id)
        return {"ok": True, "duplicate": True}
    license_id = None
    subscription_id = None
    if event_type in (
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
        "invoice.paid",
        "invoice.payment_succeeded",
        "payment_intent.succeeded",
        "customer.subscription.created",
    ):
        email = extract_email_stripe(payload)
        obj = payload.get("data", {}).get("object", {}) or {}
        meta = dict(obj.get("subscription_details", {}).get("metadata") or {})
        meta.update(obj.get("metadata") or {})
        product_slug = meta.get("product_slug")
        # Tier comes from our own checkout metadata (pro/ultra). Without it a
        # license would silently map to the free Standard tier in WatchNexus.
        plan = (meta.get("plan") or "").strip().lower()

        is_subscription_event = event_type == "customer.subscription.created" or \
            (event_type == "checkout.session.completed" and obj.get("mode") == "subscription") or \
            (event_type in ("invoice.paid", "invoice.payment_succeeded") and obj.get("subscription"))

        if is_subscription_event:
            provider_sub_id = obj.get("subscription") or obj.get("id")
            # For checkout/completed, the subscription ID is nested
            if event_type == "checkout.session.completed":
                provider_sub_id = obj.get("subscription")
            # For invoice events, the lines data has pricing
            billing_period = "monthly"
            price = 0
            lines = obj.get("lines", {}).get("data", []) if isinstance(obj.get("lines"), dict) else \
                    (obj.get("lines", []) if isinstance(obj.get("lines"), list) else [])
            if lines and isinstance(lines, list):
                first = lines[0] if lines else {}
                plan_data = first.get("plan") or {}
                interval = plan_data.get("interval", "month") if isinstance(plan_data, dict) else "month"
                billing_period = "monthly" if interval == "month" else "yearly" if interval == "year" else interval
                amount = first.get("amount", 0) or 0
                price = float(amount) / 100
            subscription_id = await _provision_subscription(
                email, product_slug, plan=plan or "standard", source="stripe",
                provider_sub_id=provider_sub_id, billing_period=billing_period,
                price=price, currency="USD")
        elif event_type not in ("checkout.session.completed",
                                "checkout.session.async_payment_succeeded"):
            # One-time purchases are fulfilled from the Checkout Session only.
            # Stripe also emits payment_intent.succeeded / invoice.paid for the
            # same payment; those carry no order metadata and used to mint a
            # second (Standard) serial for the buyer.
            await _store_event("stripe", event_type, "ignored", body, payload,
                               provider_event_id=provider_event_id)
            return {"ok": True, "ignored": True}
        elif obj.get("payment_status") not in (None, "paid", "no_payment_required"):
            # Async methods (e.g. bank debits) complete later via
            # checkout.session.async_payment_succeeded.
            await _store_event("stripe", event_type, "ignored", body, payload,
                               provider_event_id=provider_event_id,
                               error=f"payment_status={obj.get('payment_status')}")
            return {"ok": True, "ignored": True}
        else:
            order_ref = meta.get("order_ref")
            if order_ref:
                from routers.orders import _fulfill_order
                order = await db.orders.find_one(
                    {"reference": str(order_ref).strip().upper()}, {"_id": 0})
                if not order:
                    await _store_event("stripe", event_type, "error", body, payload,
                                       provider_event_id=provider_event_id,
                                       error=f"order_ref {order_ref} not found")
                    return {"ok": False, "error": "order not found"}
                amount_total = obj.get("amount_total") or obj.get("amount")
                expected_cents = int(round(float(order.get("price_cad", 0)) * 100))
                if amount_total and int(amount_total) != expected_cents:
                    await _store_event("stripe", event_type, "error", body, payload,
                                       provider_event_id=provider_event_id,
                                       error=f"amount_mismatch: got {amount_total}, expected {expected_cents}")
                    return {"ok": False, "error": "amount_mismatch"}
                try:
                    fulfilled = await _fulfill_order(
                        order, notes="Paid via Stripe", actor_email="stripe:webhook")
                    license_id = fulfilled.get("license_id")
                except HTTPException as e:
                    await _store_event("stripe", event_type, "error", body, payload,
                                       provider_event_id=provider_event_id,
                                       error=f"fulfill failed: {e.detail}")
                    return {"ok": False, "error": e.detail}
            elif plan in ("pro", "ultra"):
                license_id = await _provision_license(email, product_slug, plan=plan, source="stripe")
            else:
                await _store_event("stripe", event_type, "error", body, payload,
                                   provider_event_id=provider_event_id,
                                   error="no order_ref or plan metadata - cannot determine tier")
                return {"ok": False, "error": "missing order_ref/plan metadata"}
    await _store_event("stripe", event_type, "processed", body, payload,
                       provider_event_id=provider_event_id, license_id=license_id)
    return {"ok": True, "license_id": license_id, "subscription_id": subscription_id}


# ---------------- PayPal ----------------
@router.post("/paypal")
async def paypal_webhook(request: Request):
    """Completes PayPal orders even when the buyer never returns to /checkout.
    Deliveries are verified with PayPal (verify-webhook-signature) before use."""
    import paypal
    from routers.orders import fulfill_paypal
    body = await request.body()
    try:
        payload = json.loads(body)
    except Exception as e:
        await _store_event("paypal", "unknown", "parse_error", body, None, error=str(e))
        raise HTTPException(400, "Invalid JSON")
    event_type = payload.get("event_type", "unknown")
    event_id = payload.get("id")
    if not await paypal.verify_webhook(request.headers, payload):
        await _store_event("paypal", event_type, "signature_invalid", body, None,
                           error="verification failed or PAYPAL_WEBHOOK_ID not set")
        raise HTTPException(401, "Invalid signature")
    if await _is_duplicate("paypal", event_id):
        return {"ok": True, "duplicate": True}
    resource = payload.get("resource") or {}
    if event_type == "CHECKOUT.ORDER.APPROVED":
        pp_order_id = resource.get("id")
    elif event_type == "PAYMENT.CAPTURE.COMPLETED":
        pp_order_id = ((resource.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id")
    else:
        await _store_event("paypal", event_type, "ignored", body, payload, provider_event_id=event_id)
        return {"ok": True, "ignored": True}
    order = await db.orders.find_one({"paypal_order_id": pp_order_id}, {"_id": 0}) if pp_order_id else None
    if not order:
        await _store_event("paypal", event_type, "error", body, payload, provider_event_id=event_id,
                           error=f"no order for PayPal order {pp_order_id}")
        return {"ok": False, "error": "order not found"}
    license_id = order.get("license_id")
    if order["status"] == "pending_payment":
        try:
            pp_order = await (paypal.capture_order(pp_order_id) if event_type == "CHECKOUT.ORDER.APPROVED"
                              else paypal.get_order(pp_order_id))
            fulfilled = await fulfill_paypal(order, pp_order, "paypal:webhook")
            license_id = fulfilled.get("license_id")
        except (HTTPException, paypal.PayPalError) as e:
            await _store_event("paypal", event_type, "error", body, payload, provider_event_id=event_id,
                               error=str(getattr(e, "detail", e)))
            return {"ok": False, "error": str(getattr(e, "detail", e))}
    await _store_event("paypal", event_type, "processed", body, payload,
                       provider_event_id=event_id, license_id=license_id)
    return {"ok": True, "license_id": license_id}

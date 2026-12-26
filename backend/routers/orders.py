"""Purchase portal (in-house checkout) routes.

A buyer picks Pro / Ultra on the public /checkout page, drops their email,
and a *pending order* is recorded here. The buyer pays admin directly
(e-transfer / PayPal to admin@watchnexus.ca) and the admin marks the order
as PAID from the admin dashboard — that marks the order paid, issues the
short serial via the normal license pipeline, and emails it to the buyer.

This keeps the flow payment-provider-free today while leaving the order
records in place so Stripe / PayPal can be layered in later behind the same
mark-paid path (webhooks would just call the same fulfill function).
"""
import re
import secrets
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field

from audit import log as audit_log
from auth import get_current_admin, require_admin_role, _client_ip
from db import db, now_iso, serialize_doc
import runtime_settings

router = APIRouter(tags=["orders"])
admin_prefix = "/admin"

ORDER_STATUSES = ("pending_payment", "fulfilling", "paid", "canceled")


def _escape_regex(value: str) -> str:
    return re.escape(value)


def _plan_info(plan: str) -> Optional[dict]:
    """Plan metadata. Prices default to the CAD one-time prices but are
    overridable from the admin Settings UI (checkout category)."""
    p = (plan or "").strip().lower()
    if p == "pro":
        return {
            "plan": "pro",
            "name": "WatchNexus Pro",
            "tier": "PRO",
            "product_slug": "watchnexus-pro",
            "price_cad": float(runtime_settings.get("CHECKOUT_PRO_PRICE_CAD", "35")),
            "seats": 1,
        }
    if p == "ultra":
        return {
            "plan": "ultra",
            "name": "WatchNexus Ultra",
            "tier": "ULT",
            "product_slug": "watchnexus-pro",
            "price_cad": float(runtime_settings.get("CHECKOUT_ULTRA_PRICE_CAD", "60")),
            "seats": 1,
        }
    return None


def _new_reference() -> str:
    return "ORD-" + secrets.token_hex(8).upper()


def _payment_email() -> str:
    return runtime_settings.get("CHECKOUT_PAYMENT_EMAIL", "admin@watchnexus.ca")


# ── Public (no auth): plans + order creation + status lookup ─────────────────

@router.get("/orders/plans")
async def orders_plans():
    """Public catalog for the checkout page (prices, payment destination)."""
    out = []
    for plan in ("pro", "ultra"):
        info = _plan_info(plan)
        out.append({
            "plan": info["plan"],
            "name": info["name"],
            "tier": info["tier"],
            "price_cad": info["price_cad"],
            "currency": "CAD",
            "seats": info["seats"],
            "one_time": True,
        })
    import paypal
    return {
        "plans": out,
        "payment_email": _payment_email(),
        "payment_methods": runtime_settings.get(
            "CHECKOUT_PAYMENT_METHODS", "Interac e-Transfer (Canada) or PayPal"),
        "stripe_enabled": runtime_settings.get("STRIPE_SECRET_KEY").startswith(("sk_", "rk_")),
        "paypal_enabled": paypal.enabled(),
    }


class OrderCreateIn(BaseModel):
    plan: str = Field(pattern="^(pro|ultra)$")
    email: EmailStr
    buyer_name: Optional[str] = Field(None, max_length=120)


@router.post("/orders")
async def orders_create(body: OrderCreateIn, request: Request):
    """Create a pending order for a one-time license purchase."""
    info = _plan_info(body.plan)
    if not info:
        raise HTTPException(400, "Unsupported plan")
    order_id = str(uuid.uuid4())
    doc = {
        "id": order_id,
        "reference": _new_reference(),
        "plan": info["plan"],
        "plan_name": info["name"],
        "tier": info["tier"],
        "product_slug": info["product_slug"],
        "price_cad": info["price_cad"],
        "currency": "CAD",
        "seats": info["seats"],
        "email": str(body.email).lower(),
        "buyer_name": body.buyer_name,
        "status": "pending_payment",
        "created_at": now_iso(),
        "paid_at": None,
        "canceled_at": None,
        "license_id": None,
        "license_key": None,
        "notes": None,
        "fulfilled_by": None,
        "fulfilled_at": None,
        "updated_at": now_iso(),
    }
    await db.orders.insert_one(doc)
    await audit_log("system", None, body.email.lower(), "order.create",
                    "order", order_id,
                    meta={"plan": info["plan"], "price_cad": info["price_cad"]},
                    severity="info", ip=_client_ip(request))
    return {
        **serialize_doc(doc),
        "payment_email": _payment_email(),
        "payment_instructions": runtime_settings.get(
            "CHECKOUT_PAYMENT_INSTRUCTIONS",
            "Pay the exact amount to the address above via Interac e-Transfer "
            "(Canada) or PayPal. Include your order reference in the message. "
            "Once payment is confirmed, your WatchNexus serial will be emailed "
            "to the address you provided."),
    }


@router.get("/orders/{ref}")
async def orders_lookup(ref: str):
    """Public order status lookup by reference (unguessable code)."""
    order = await db.orders.find_one({"reference": ref.strip().upper()}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    return serialize_doc(order)


# ── Stripe Checkout (additional payment option) ──────────────────────────────

@router.post("/orders/{ref}/stripe-checkout")
async def order_stripe_checkout(ref: str, request: Request):
    """Create a Stripe Checkout Session for an order and return its hosted URL."""
    import requests

    secret = runtime_settings.get("STRIPE_SECRET_KEY")
    if not secret or not secret.startswith(("sk_", "rk_")):
        raise HTTPException(503, "Stripe checkout is not configured yet")

    order = await db.orders.find_one({"reference": ref.strip().upper()}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    if order["status"] != "pending_payment":
        raise HTTPException(400, f"Order is {order['status']} - cannot pay for it")

    public_url = (runtime_settings.get("APP_PUBLIC_URL")
                  or "https://licenses.watchnexus.ca").rstrip("/")
    amount_cents = int(round(float(order.get("price_cad", 0)) * 100))

    data = {
        "mode": "payment",
        "customer_email": order["email"],
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": order.get("currency", "cad").lower(),
        "line_items[0][price_data][unit_amount]": str(amount_cents),
        "line_items[0][price_data][product_data][name]": order.get("plan_name", "WatchNexus"),
        "success_url": f"{public_url}/checkout?ref={order['reference']}&status=paid",
        "cancel_url": f"{public_url}/checkout?ref={order['reference']}&status=canceled",
        "metadata[order_ref]": order["reference"],
        "metadata[plan]": order["plan"],
    }
    try:
        r = requests.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(secret, ""),
            data=data,
            timeout=20,
        )
    except Exception as e:
        raise HTTPException(502, f"Stripe request failed: {e}")
    if r.status_code != 200:
        raise HTTPException(502, f"Stripe error {r.status_code}: {r.text[:300]}")

    sess = r.json()
    await audit_log("system", None, order["email"], "order.stripe_checkout",
                    "order", order["id"],
                    meta={"reference": order["reference"],
                          "stripe_session": sess.get("id")},
                    severity="info", ip=_client_ip(request))
    return {"url": sess["url"], "session_id": sess["id"]}



# ── PayPal Checkout (instant serial; manual PayPal-to-email stays as fallback) ──

async def _pending_order(ref: str) -> dict:
    order = await db.orders.find_one({"reference": ref.strip().upper()}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    return order


@router.post("/orders/{ref}/paypal-checkout")
async def order_paypal_checkout(ref: str, request: Request):
    """Create a PayPal order and return the URL where the buyer approves it."""
    import paypal
    if not paypal.enabled():
        raise HTTPException(503, "PayPal checkout is not configured yet")
    order = await _pending_order(ref)
    if order["status"] != "pending_payment":
        raise HTTPException(400, f"Order is {order['status']} - cannot pay for it")
    public_url = (runtime_settings.get("APP_PUBLIC_URL") or "https://licenses.watchnexus.ca").rstrip("/")
    try:
        pp = await paypal.create_order(
            order,
            return_url=f"{public_url}/checkout?ref={order['reference']}&paypal=return",
            cancel_url=f"{public_url}/checkout?ref={order['reference']}&paypal=cancel")
    except paypal.PayPalError as e:
        raise HTTPException(502 if e.status != 503 else 503, f"PayPal: {e}")
    await db.orders.update_one({"id": order["id"]}, {"$set": {
        "paypal_order_id": pp["id"], "payment_provider": "paypal", "updated_at": now_iso()}})
    await audit_log("system", None, order["email"], "order.paypal_checkout", "order", order["id"],
                    meta={"reference": order["reference"], "paypal_order": pp["id"]},
                    severity="info", ip=_client_ip(request))
    return {"url": pp["approve_url"], "paypal_order_id": pp["id"]}


async def fulfill_paypal(order: dict, pp_order: dict, actor: str) -> dict:
    """Verify a captured PayPal order against our order and fulfil it (shared with the webhook)."""
    import paypal
    cap = paypal.completed_capture(pp_order)
    if not cap:
        raise HTTPException(402, f"PayPal payment is not completed (status {pp_order.get('status')})")
    if (cap.get("reference") or "").upper() != order["reference"]:
        raise HTTPException(400, "PayPal payment does not belong to this order")
    if not paypal.amount_matches(cap, order):
        raise HTTPException(400, f"PayPal amount mismatch: paid {cap.get('amount')} {cap.get('currency')}")
    await db.orders.update_one({"id": order["id"]}, {"$set": {"paypal_capture_id": cap.get("capture_id")}})
    return await _fulfill_order(
        order, notes=f"Paid via PayPal (order {order['reference']}, capture {cap.get('capture_id')})",
        actor_email=actor)


@router.post("/orders/{ref}/paypal-capture")
async def order_paypal_capture(ref: str, request: Request):
    """Called when the buyer returns from PayPal: capture the payment and issue the serial."""
    import paypal
    order = await _pending_order(ref)
    if order["status"] in ("paid", "fulfilling"):
        return {"status": order["status"], "reference": order["reference"]}
    if order["status"] != "pending_payment" or not order.get("paypal_order_id"):
        raise HTTPException(400, "No PayPal payment is in progress for this order")
    try:
        pp_order = await paypal.capture_order(order["paypal_order_id"])
    except paypal.PayPalError as e:
        if e.issue in ("ORDER_NOT_APPROVED", "PAYER_ACTION_REQUIRED"):
            raise HTTPException(409, "Payment was not approved on PayPal yet")
        if e.issue == "INSTRUMENT_DECLINED":
            raise HTTPException(402, "PayPal declined the payment method. Please try again on PayPal.")
        raise HTTPException(502, f"PayPal: {e}")
    fulfilled = await fulfill_paypal(order, pp_order, "paypal:checkout")
    await audit_log("system", None, order["email"], "order.paypal_capture", "order", order["id"],
                    meta={"reference": order["reference"], "license_id": fulfilled.get("license_id")},
                    severity="info", ip=_client_ip(request))
    return {"status": fulfilled.get("status"), "reference": order["reference"]}


# ── Admin: list + fulfill (mark paid -> issue serial + email) ────────────────

@router.get(f"{admin_prefix}/orders")
async def orders_list(admin=Depends(get_current_admin),
                      status: Optional[str] = None,
                      q: Optional[str] = None,
                      limit: int = 200):
    query = {}
    if status:
        if status not in ORDER_STATUSES:
            raise HTTPException(400, f"status must be one of {ORDER_STATUSES}")
        query["status"] = status
    if q:
        escaped = _escape_regex(q)
        query["$or"] = [
            {"reference": {"$regex": escaped, "$options": "i"}},
            {"email": {"$regex": escaped, "$options": "i"}},
            {"buyer_name": {"$regex": escaped, "$options": "i"}},
        ]
    docs = await db.orders.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)
    return serialize_doc(docs)


class OrderMarkPaidIn(BaseModel):
    notes: Optional[str] = None


async def _fulfill_order(order: dict, notes: Optional[str],
                         actor_email: str) -> dict:
    """Shared fulfill path: issue the serial + email it, mark order paid.

    Admin mark-paid and the Stripe webhook can race (or an admin can
    double-click), so the order is atomically claimed first: only the caller
    that flips pending_payment -> fulfilling issues a license."""
    claimed = await db.orders.find_one_and_update(
        {"id": order["id"], "status": "pending_payment"},
        {"$set": {"status": "fulfilling", "updated_at": now_iso()}},
        projection={"_id": 0},
    )
    if not claimed:
        current = await db.orders.find_one({"id": order["id"]}, {"_id": 0}) or order
        if current["status"] in ("paid", "fulfilling"):
            return current
        raise HTTPException(400, f"Order is {current['status']} - cannot mark paid")

    from routers.admin import _create_license

    try:
        product = await db.products.find_one({"slug": order["product_slug"]}, {"_id": 0})
        if not product:
            product = await db.products.find_one({}, {"_id": 0}, sort=[("created_at", 1)])
        if not product:
            raise HTTPException(400, "No product configured to issue a license against")

        lic = await _create_license(
            product_id=product["id"],
            customer_email=order["email"],
            plan=order["plan"],
            seats=order.get("seats", 1),
            expires_at=None,
            notes=notes or order.get("notes"),
            source="checkout",
        )
    except Exception:
        # Release the claim so the order can be retried.
        await db.orders.update_one({"id": order["id"], "status": "fulfilling"},
                                   {"$set": {"status": "pending_payment"}})
        raise
    update = {
        "status": "paid",
        "paid_at": now_iso(),
        "license_id": lic["id"],
        "license_key": lic["key"],
        "fulfilled_by": actor_email,
        "fulfilled_at": now_iso(),
        "updated_at": now_iso(),
    }
    if notes:
        update["notes"] = notes
    await db.orders.update_one({"id": order["id"]}, {"$set": update})
    return {**order, **update}


@router.post(f"{admin_prefix}/orders/{{oid}}/mark-paid")
async def order_mark_paid(oid: str, body: OrderMarkPaidIn, request: Request,
                          admin=Depends(require_admin_role("admin"))):
    """Confirm payment: issues the serial via the normal pipeline (which emails
    it) and marks the order PAID."""
    order = await db.orders.find_one({"id": oid}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    fulfilled = await _fulfill_order(order, body.notes, admin.get("email"))
    await audit_log("admin", admin["id"], admin["email"], "order.mark_paid",
                    "order", oid,
                    meta={"plan": order["plan"], "email": order["email"],
                          "license_id": fulfilled.get("license_id"),
                          "reference": order["reference"]},
                    severity="warning", ip=_client_ip(request))
    return serialize_doc(fulfilled)


@router.post(f"{admin_prefix}/orders/{{oid}}/cancel")
async def order_cancel(oid: str, request: Request,
                       admin=Depends(require_admin_role("admin"))):
    """Cancel a pending order (e.g. payment never arrived / duplicate)."""
    order = await db.orders.find_one({"id": oid}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    if order["status"] in ("paid", "fulfilling"):
        raise HTTPException(400, "Cannot cancel a paid order - revoke the license instead")
    if order["status"] == "canceled":
        return {"ok": True, "already_canceled": True}
    await db.orders.update_one(
        {"id": oid},
        {"$set": {"status": "canceled", "canceled_at": now_iso(), "updated_at": now_iso()}},
    )
    await audit_log("admin", admin["id"], admin["email"], "order.cancel",
                    "order", oid, severity="warning",
                    meta={"reference": order["reference"], "email": order["email"]},
                    ip=_client_ip(request))
    return {"ok": True}


@router.post(f"{admin_prefix}/orders/{{oid}}/resend-email")
async def order_resend_email(oid: str, request: Request,
                             admin=Depends(require_admin_role("admin"))):
    """Re-send the serial email for an already-paid order."""
    order = await db.orders.find_one({"id": oid}, {"_id": 0})
    if not order:
        raise HTTPException(404, "Order not found")
    if order["status"] != "paid":
        raise HTTPException(400, "Only paid orders have a serial to resend")
    lic = await db.licenses.find_one({"id": order["license_id"]}, {"_id": 0})
    if not lic:
        raise HTTPException(404, "Linked license not found")

    from email_sender import render_purchase_email, send_email
    product = await db.products.find_one({"id": lic["product_id"]}, {"_id": 0})
    portal_url = (runtime_settings.get("CUSTOMER_PORTAL_URL")
                  or runtime_settings.get("APP_PUBLIC_URL").rstrip("/") + "/portal")
    subject, html = render_purchase_email(
        customer_email=order["email"],
        license_key=lic["key"],
        product_name=(product.get("name") if product else None) or lic["product_slug"],
        plan=lic["plan"],
        seats=lic["seats"],
        source="checkout",
        portal_url=portal_url,
    )
    result = send_email(order["email"], subject, html)
    await audit_log("admin", admin["id"], admin["email"], "order.resend_email",
                    "order", oid, meta={"to": order["email"],
                                        "sent": result.get("sent", False),
                                        "provider": result.get("provider")},
                    ip=_client_ip(request))
    return result

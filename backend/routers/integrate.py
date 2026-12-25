"""Server-to-server integrator endpoints (used by your product/app).
Protected by X-API-Key. Rate limited."""
import hashlib
import time
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field

from auth import get_api_key, _client_ip
from audit import log as audit_log
from crypto_core import (compute_fingerprint, get_rsa_public_pem,
                         issue_activation_token, validate_activation_token)
from db import db, now_iso, serialize_doc

from routers.admin import _create_license

router = APIRouter(prefix="/integrate", tags=["integrate"])


def _require_scope(api_key: dict, required_scope: str):
    scopes = api_key.get("scopes") or []
    if required_scope not in scopes:
        raise HTTPException(status_code=403,
                            detail=f"API key missing required scope: {required_scope}")


class ActivateIn(BaseModel):
    license_key: str
    hardware_id: Optional[str] = None
    domain: Optional[str] = None
    device_name: Optional[str] = Field(None, max_length=120)


class ValidateIn(BaseModel):
    activation_token: str
    hardware_id: Optional[str] = None
    domain: Optional[str] = None


class DeactivateIn(BaseModel):
    activation_token: Optional[str] = None
    license_key: Optional[str] = None
    hardware_id: Optional[str] = None
    domain: Optional[str] = None


class MintIn(BaseModel):
    customer_email: EmailStr
    product_id: Optional[str] = None
    product_slug: Optional[str] = None
    plan: str = "standard"
    seats: int = Field(default=1, ge=1, le=100)
    expires_at: Optional[str] = None
    notes: Optional[str] = None


async def _resolve_license(key: str) -> dict | None:
    key = (key or "").strip().upper()
    if not key:
        return None
    return await db.licenses.find_one({"key": key}, {"_id": 0})


def plan_to_tier(plan: str | None) -> str:
    """Canonical tier for a plan name (mirrors the WNX-<TIER> serial prefix)."""
    p = (plan or "").lower()
    if "ult" in p:
        return "ultra"
    if "pro" in p:
        return "pro"
    return "standard"


def _license_view(lic: dict) -> dict:
    return {"id": lic["id"], "plan": lic["plan"], "tier": plan_to_tier(lic["plan"]),
            "product": lic["product_slug"]}


@router.post("/activate")
async def activate(body: ActivateIn, request: Request, api_key=Depends(get_api_key)):
    _require_scope(api_key, "activate")
    lic = await _resolve_license(body.license_key)
    if not lic:
        raise HTTPException(400, "Invalid license key")
    if lic["status"] != "active":
        raise HTTPException(403, f"License is {lic['status']}")

    if lic.get("subscription_id"):
        sub = await db.subscriptions.find_one({"id": lic["subscription_id"]}, {"_id": 0})
        if sub:
            from routers.subscriptions import resolve_subscription_status
            sub = await resolve_subscription_status(sub)
            if sub["status"] != "active":
                raise HTTPException(403, f"Subscription is {sub['status']}")
            if sub.get("current_period_end") and sub["current_period_end"] != lic.get("expires_at"):
                await db.licenses.update_one(
                    {"id": lic["id"]},
                    {"$set": {"expires_at": sub["current_period_end"]}})
                lic["expires_at"] = sub["current_period_end"]

    if lic.get("expires_at"):
        from datetime import datetime, timezone
        try:
            exp_dt = datetime.fromisoformat(lic["expires_at"].replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt < datetime.now(timezone.utc):
                await db.licenses.update_one({"id": lic["id"]}, {"$set": {"status": "expired"}})
                raise HTTPException(403, "License is expired")
        except (ValueError, TypeError):
            raise HTTPException(400, f"Invalid expires_at format: {lic['expires_at']}")

    fp = compute_fingerprint(lic["fingerprint_mode"], body.hardware_id, body.domain)

    existing = await db.activations.find_one(
        {"license_id": lic["id"], "fingerprint": fp, "status": "active"}, {"_id": 0})
    if existing:
        token = issue_activation_token(lic["id"], fp, existing["id"])
        await db.activations.update_one(
            {"id": existing["id"]},
            {"$set": {"last_seen_at": now_iso(), "last_ip": _client_ip(request)}})
        return {
            "activation_id": existing["id"],
            "activation_token": token["token"],
            "expires_at": token["exp"],
            "grace_until": token["grace_until"],
            "license": _license_view(lic),
            "reused": True,
        }

    aid = str(uuid.uuid4())
    doc = {
        "id": aid,
        "license_id": lic["id"],
        "product_slug": lic["product_slug"],
        "customer_email": lic.get("customer_email"),
        "fingerprint": fp,
        "hardware_id": body.hardware_id,
        "domain": body.domain,
        "device_name": body.device_name or (body.hardware_id or body.domain or "unknown device"),
        "status": "active",
        # Monotonic claim order used to settle concurrent activations (see below).
        "claimed_at_ns": time.time_ns(),
        "created_at": now_iso(),
        "last_seen_at": now_iso(),
        "first_ip": _client_ip(request),
        "last_ip": _client_ip(request),
    }
    seat_msg = f"Seat limit reached ({lic['seats']}). Deactivate a device first."
    active_q = {"license_id": lic["id"], "status": "active"}
    # Enforce the cap on both paths — reclaiming a deactivated row must not
    # bypass it (e.g. after an admin lowers a license's seat count).
    if await db.activations.count_documents(active_q) >= lic["seats"]:
        raise HTTPException(403, seat_msg)
    # Reclaim a deactivated slot when one exists (keeps row count bounded).
    res = await db.activations.find_one_and_update(
        {"license_id": lic["id"], "status": {"$ne": "active"}},
        {"$set": doc},
        return_document=True,
        projection={"_id": 0},
    )
    if not res:
        await db.activations.insert_one(doc)
    # Concurrent activations can all pass the pre-check. Settle it deterministically: the
    # earliest claims (claim time, then id) up to the seat count keep their seat and the
    # rest roll back. Previously every racer saw "over the cap" and rolled itself back,
    # so a burst could leave the buyer with no activation at all.
    if await db.activations.count_documents(active_q) > lic["seats"]:
        winners = await db.activations.find(active_q, {"_id": 0, "id": 1}) \
            .sort([("claimed_at_ns", 1), ("id", 1)]).limit(lic["seats"]).to_list(lic["seats"])
        if aid not in {w["id"] for w in winners}:
            await db.activations.update_one(
                {"id": aid}, {"$set": {"status": "deactivated", "deactivated_at": now_iso(),
                                       "deactivated_reason": "seat_limit_race"}})
            raise HTTPException(403, seat_msg)
    token = issue_activation_token(lic["id"], fp, aid)
    await audit_log("integrator", api_key.get("id"), api_key.get("name"),
                    "activation.create", "activation", aid,
                    meta={"license_id": lic["id"], "fp": fp[:12]},
                    ip=_client_ip(request))
    return {
        "activation_id": aid,
        "activation_token": token["token"],
        "expires_at": token["exp"],
        "grace_until": token["grace_until"],
        "license": _license_view(lic),
        "reused": False,
    }


@router.post("/validate")
async def validate(body: ValidateIn, request: Request, api_key=Depends(get_api_key)):
    _require_scope(api_key, "validate")
    decoded = validate_activation_token(body.activation_token)
    if not decoded["valid"]:
        return {"valid": False, "mode": decoded["mode"], "reason": decoded.get("reason")}
    claims = decoded["claims"]
    lic = await db.licenses.find_one({"id": claims["sub"]}, {"_id": 0})
    if not lic:
        return {"valid": False, "mode": "license_not_found"}
    if lic["status"] != "active":
        return {"valid": False, "mode": f"license_{lic['status']}"}

    if lic.get("subscription_id"):
        sub = await db.subscriptions.find_one({"id": lic["subscription_id"]}, {"_id": 0})
        if sub:
            from routers.subscriptions import resolve_subscription_status
            sub = await resolve_subscription_status(sub)
            if sub["status"] != "active":
                return {"valid": False, "mode": f"subscription_{sub['status']}"}

    activation = await db.activations.find_one({"id": claims.get("aid")}, {"_id": 0})
    if not activation or activation["status"] != "active":
        return {"valid": False, "mode": "activation_revoked"}
    if body.hardware_id or body.domain:
        new_fp = compute_fingerprint(lic["fingerprint_mode"], body.hardware_id, body.domain)
        if new_fp != claims.get("fp"):
            return {"valid": False, "mode": "fingerprint_mismatch"}
    await db.activations.update_one({"id": activation["id"]},
                                    {"$set": {"last_seen_at": now_iso(),
                                              "last_ip": _client_ip(request)}})
    return {
        "valid": True,
        "mode": decoded["mode"],
        "license": {**_license_view(lic),
                    "expires_at": lic.get("expires_at"), "seats": lic["seats"]},
        "activation": {"id": activation["id"], "device_name": activation.get("device_name")},
        "expires_at": claims.get("exp"),
        "grace_until": claims.get("grace_until"),
    }


@router.post("/deactivate")
async def deactivate(body: DeactivateIn, request: Request, api_key=Depends(get_api_key)):
    _require_scope(api_key, "deactivate")
    activation_id = None
    if body.activation_token:
        d = validate_activation_token(body.activation_token)
        if d["valid"]:
            activation_id = d["claims"].get("aid")
    if not activation_id and body.license_key:
        lic = await _resolve_license(body.license_key)
        if not lic:
            raise HTTPException(400, "Invalid license key")
        fp = compute_fingerprint(lic["fingerprint_mode"], body.hardware_id, body.domain)
        existing = await db.activations.find_one(
            {"license_id": lic["id"], "fingerprint": fp, "status": "active"})
        if existing:
            activation_id = existing["id"]
    if not activation_id:
        raise HTTPException(404, "Activation not found")
    res = await db.activations.update_one(
        {"id": activation_id, "status": "active"},
        {"$set": {"status": "deactivated", "deactivated_at": now_iso(),
                  "deactivated_reason": "client_request"}})
    if not res.matched_count:
        raise HTTPException(404, "Already deactivated")
    await audit_log("integrator", api_key.get("id"), api_key.get("name"),
                    "activation.deactivate", "activation", activation_id, severity="warning",
                    ip=_client_ip(request))
    return {"ok": True, "activation_id": activation_id}


@router.post("/mint")
async def mint(body: MintIn, request: Request, api_key=Depends(get_api_key)):
    _require_scope(api_key, "mint")
    product = None
    if body.product_id:
        product = await db.products.find_one({"id": body.product_id}, {"_id": 0})
    if not product and body.product_slug:
        product = await db.products.find_one({"slug": body.product_slug}, {"_id": 0})
    if not product:
        raise HTTPException(400, "Invalid product_id or product_slug")

    doc = await _create_license(
        product_id=product["id"],
        customer_email=str(body.customer_email),
        plan=body.plan,
        seats=body.seats,
        expires_at=body.expires_at,
        notes=body.notes,
        source="website",
    )
    await audit_log("integrator", api_key.get("id"), api_key.get("name"),
                    "license.mint", "license", doc["id"],
                    meta={"product": doc["product_slug"], "email": str(body.customer_email)},
                    ip=_client_ip(request))
    return serialize_doc(doc)


@router.get("/rsa-public-key")
async def public_key():
    return {"pem": get_rsa_public_pem()}

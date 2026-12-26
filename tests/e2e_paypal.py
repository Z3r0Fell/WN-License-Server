"""LOCAL ONLY: PayPal checkout E2E against the fake PayPal server (no real PayPal contacted)."""
import json, os, subprocess, sys, time, urllib.request, urllib.error

B = os.environ.get("BASE_URL", "http://127.0.0.1:18101") + "/api"
results = []


def req(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def fake(path):
    # The fake PayPal only listens on the internal docker network; reach it via the backend container.
    code = f"import urllib.request;urllib.request.urlopen(urllib.request.Request('http://fake-paypal:8080{path}',data=b'',method='POST'))"
    subprocess.run(["docker", "exec", "wnls-test-backend", "python", "-c", code], check=True)


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))


def new_order(plan="pro"):
    s, o = req("POST", f"{B}/orders", {"plan": plan, "email": "paypal-e2e@example.com"})
    assert s == 200, (s, o)
    return o


def hook(event, sig="valid-sig"):
    h = {"paypal-auth-algo": "SHA256withRSA", "paypal-cert-url": "https://api.sandbox.paypal.com/cert",
         "paypal-transmission-id": event["id"], "paypal-transmission-sig": sig,
         "paypal-transmission-time": "2026-12-25T00:00:00Z"}
    return req("POST", f"{B}/webhooks/paypal", event, h)


s, plans = req("GET", f"{B}/orders/plans")
check("plans advertise paypal_enabled", s == 200 and plans.get("paypal_enabled") is True, plans)

# 1) Happy path: checkout -> approve -> capture -> serial
o = new_order("pro")
s, co = req("POST", f"{B}/orders/{o['reference']}/paypal-checkout")
check("paypal-checkout returns approve URL", s == 200 and "paypal.com" in co.get("url", ""), co)
s, early = req("POST", f"{B}/orders/{o['reference']}/paypal-capture")
check("capture before approval -> 409", s == 409, (s, early))
fake(f"/test/approve/{co['paypal_order_id']}")
s, cap = req("POST", f"{B}/orders/{o['reference']}/paypal-capture")
check("capture after approval -> paid", s == 200 and cap.get("status") == "paid", (s, cap))
s, got = req("GET", f"{B}/orders/{o['reference']}")
check("order has serial", got.get("status") == "paid" and str(got.get("license_key", "")).startswith("WNX-PRO-"), got)
check("order records PayPal capture", bool(got.get("paypal_capture_id")), got)
serial = got.get("license_key")
s, again = req("POST", f"{B}/orders/{o['reference']}/paypal-capture")
s2, got2 = req("GET", f"{B}/orders/{o['reference']}")
check("repeat capture is idempotent (same serial)", s == 200 and got2.get("license_key") == serial, (s, again))
s, co2 = req("POST", f"{B}/orders/{o['reference']}/paypal-checkout")
check("paid order cannot start a new PayPal payment", s == 400, (s, co2))

# 2) Amount tampered at PayPal -> no serial
o = new_order("ultra")
s, co = req("POST", f"{B}/orders/{o['reference']}/paypal-checkout")
fake(f"/test/approve/{co['paypal_order_id']}")
fake(f"/test/amount/{co['paypal_order_id']}?value=1.00")
s, cap = req("POST", f"{B}/orders/{o['reference']}/paypal-capture")
s2, got = req("GET", f"{B}/orders/{o['reference']}")
check("amount mismatch rejected, no serial", s == 400 and got.get("status") == "pending_payment" and not got.get("license_key"), (s, cap, got.get("status")))

# 3) Webhook path (buyer never returns): APPROVED event captures + fulfils
o = new_order("pro")
s, co = req("POST", f"{B}/orders/{o['reference']}/paypal-checkout")
fake(f"/test/approve/{co['paypal_order_id']}")
ev = {"id": "WH-EVT-" + co["paypal_order_id"], "event_type": "CHECKOUT.ORDER.APPROVED",
      "resource": {"id": co["paypal_order_id"]}}
s, bad = hook(ev, sig="forged")
s2, got = req("GET", f"{B}/orders/{o['reference']}")
check("forged webhook -> 401, order untouched", s == 401 and got.get("status") == "pending_payment", (s, bad))
s, wh = hook(ev)
s2, got = req("GET", f"{B}/orders/{o['reference']}")
check("verified APPROVED webhook fulfils order", s == 200 and wh.get("ok") and got.get("status") == "paid", (s, wh, got.get("status")))
s, dup = hook(ev)
check("replayed webhook is a duplicate", s == 200 and dup.get("duplicate") is True, (s, dup))
ev2 = {"id": "WH-EVT2-" + co["paypal_order_id"], "event_type": "PAYMENT.CAPTURE.COMPLETED",
       "resource": {"id": "CAPX", "supplementary_data": {"related_ids": {"order_id": co["paypal_order_id"]}}}}
s, wh2 = hook(ev2)
s3, got3 = req("GET", f"{B}/orders/{o['reference']}")
check("CAPTURE.COMPLETED after fulfilment keeps one serial", s == 200 and got3.get("license_key") == got.get("license_key"), (s, wh2))
s, ign = hook({"id": "WH-IGN-1", "event_type": "PAYMENT.CAPTURE.REFUNDED", "resource": {}})
check("unrelated event ignored", s == 200 and ign.get("ignored") is True, (s, ign))

# 4) Buyer returns AND webhook arrives concurrently -> exactly one licence
import threading
o = new_order("pro")
s, co = req("POST", f"{B}/orders/{o['reference']}/paypal-checkout")
fake(f"/test/approve/{co['paypal_order_id']}")
ev = {"id": "WH-RACE-" + co["paypal_order_id"], "event_type": "CHECKOUT.ORDER.APPROVED",
      "resource": {"id": co["paypal_order_id"]}}
out = {}
t1 = threading.Thread(target=lambda: out.__setitem__("cap", req("POST", f"{B}/orders/{o['reference']}/paypal-capture")))
t2 = threading.Thread(target=lambda: out.__setitem__("wh", hook(ev)))
t1.start(); t2.start(); t1.join(); t2.join()
time.sleep(1)
s, got = req("GET", f"{B}/orders/{o['reference']}")
lic = subprocess.run(["docker", "exec", "wnls-test-backend", "python", "-c",
                      "import os,pymongo;c=pymongo.MongoClient(os.environ['MONGO_URL']);"
                      f"print(c[os.environ['DB_NAME']].licenses.count_documents({{'notes':{{'$regex':'{o['reference']}'}}}}))"],
                     capture_output=True, text=True)
check("concurrent return+webhook -> paid", got.get("status") == "paid", (out, got.get("status")))
check("concurrent return+webhook -> exactly one licence", lic.stdout.strip() == "1", lic.stdout.strip() or lic.stderr.strip()[-300:])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)

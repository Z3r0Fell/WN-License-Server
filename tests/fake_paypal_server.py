"""Minimal stand-in for the PayPal REST API (Orders v2 + webhook verification) for local tests.
Test helpers: POST /test/approve/<id>, POST /test/amount/<id>?value=1.00 (tamper)."""
import json, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ORDERS = {}


class H(BaseHTTPRequestHandler):
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw) if raw and raw[:1] in b"{[" else {}
        except ValueError:
            return {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        p = urlparse(self.path).path
        if p.startswith("/v2/checkout/orders/"):
            o = ORDERS.get(p.rsplit("/", 1)[1])
            return self._send(200, o) if o else self._send(404, {"name": "RESOURCE_NOT_FOUND"})
        self._send(404, {})

    def do_POST(self):
        u = urlparse(self.path); p = u.path; body = self._body()
        if p == "/v1/oauth2/token":
            if not self.headers.get("Authorization", "").startswith("Basic "):
                return self._send(401, {"error": "invalid_client"})
            return self._send(200, {"access_token": "fake-token", "expires_in": 3600})
        if self.headers.get("Authorization") != "Bearer fake-token" and not p.startswith("/test/"):
            return self._send(401, {"name": "AUTHENTICATION_FAILURE"})
        if p == "/v2/checkout/orders":
            oid = "PP" + uuid.uuid4().hex[:15].upper()
            unit = body["purchase_units"][0]
            ORDERS[oid] = {"id": oid, "status": "PAYER_ACTION_REQUIRED", "purchase_units": [
                {"reference_id": unit["reference_id"], "custom_id": unit["custom_id"], "amount": unit["amount"]}],
                "links": [{"rel": "payer-action", "href": f"https://www.sandbox.paypal.com/checkoutnow?token={oid}"}]}
            return self._send(201, ORDERS[oid])
        if p.startswith("/v2/checkout/orders/") and p.endswith("/capture"):
            oid = p.split("/")[4]; o = ORDERS.get(oid)
            if not o:
                return self._send(404, {"name": "RESOURCE_NOT_FOUND"})
            if o["status"] == "COMPLETED":
                return self._send(422, {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "ORDER_ALREADY_CAPTURED"}]})
            if o["status"] != "APPROVED":
                return self._send(422, {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "ORDER_NOT_APPROVED"}]})
            unit = o["purchase_units"][0]
            o["status"] = "COMPLETED"
            unit["payments"] = {"captures": [{"id": "CAP" + oid[2:], "status": "COMPLETED",
                                              "amount": unit.get("paid_amount", unit["amount"]), "custom_id": unit["custom_id"]}]}
            return self._send(201, o)
        if p.startswith("/test/approve/"):
            ORDERS[p.rsplit("/", 1)[1]]["status"] = "APPROVED"
            return self._send(200, {"ok": True})
        if p.startswith("/test/amount/"):
            v = parse_qs(u.query)["value"][0]
            ORDERS[p.rsplit("/", 1)[1]]["purchase_units"][0]["paid_amount"] = {"currency_code": "CAD", "value": v}
            return self._send(200, {"ok": True})
        if p == "/v1/notifications/verify-webhook-signature":
            ok = body.get("transmission_sig") == "valid-sig" and body.get("webhook_id") == "WH-TEST"
            return self._send(200, {"verification_status": "SUCCESS" if ok else "FAILURE"})
        self._send(404, {})


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()

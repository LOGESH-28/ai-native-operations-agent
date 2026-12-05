"""Backend-only client for the kit gateway (read + idempotent write). Admin routes are never used here."""
from __future__ import annotations

import asyncio
from urllib.parse import quote

import httpx

from app.config import Settings


class GatewayError(Exception):
    """kind: timeout | rate_limit | http | transport | conflict | bad_response"""

    def __init__(self, kind: str, detail: str = "", retry_after: float | None = None, status: int | None = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.retry_after = retry_after
        self.status = status


def _retry_after(resp: httpx.Response) -> float:
    try:
        return max(0.0, min(float(resp.headers.get("Retry-After", "1")), 60.0))
    except ValueError:
        return 1.0


class Gateway:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._base = settings.kit_base_url.rstrip("/")
        self._headers = {"Authorization": "Bearer " + settings.kit_tool_token}
        self._client = client or httpx.AsyncClient()

    async def _send(self, method: str, path: str, timeout: float, **kw) -> httpx.Response:
        try:
            # httpx timeouts are per-phase; wait_for gives a hard total bound.
            return await asyncio.wait_for(
                self._client.request(method, self._base + path, headers={**self._headers, **kw.pop("headers", {})}, timeout=timeout, **kw),
                timeout=timeout,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise GatewayError("timeout", f"{method} {path.split('?')[0]} timed out after {timeout:.1f}s")
        except httpx.HTTPError as e:
            raise GatewayError("transport", type(e).__name__)

    async def read_payment(self, tenant_id: str, payment_id: str, timeout: float) -> dict:
        """Authorized read tool. `tenant_id` is the AUTHENTICATED tenant injected by the server."""
        resp = await self._send("GET", f"/v1/payments/{quote(payment_id, safe='')}", timeout, params={"tenant_id": tenant_id})
        if resp.status_code == 429:
            raise GatewayError("rate_limit", "gateway rate limit", _retry_after(resp), 429)
        if resp.status_code not in (200, 404):
            raise GatewayError("http", f"status {resp.status_code}", status=resp.status_code)
        try:
            body = resp.json()
        except ValueError:
            raise GatewayError("bad_response", "non-JSON payment response")
        status = "missing" if resp.status_code == 404 else body.get("status") if isinstance(body, dict) else None
        if status not in ("held", "paid", "missing"):
            raise GatewayError("bad_response", "unexpected payment status")
        if isinstance(body, dict) and body.get("payment_id") not in (None, payment_id):
            raise GatewayError("bad_response", "payment_id mismatch in tool response")
        if isinstance(body, dict) and body.get("tenant_id") not in (None, tenant_id):
            raise GatewayError("bad_response", "tenant mismatch in tool response")
        return {"payment_id": payment_id, "status": status}

    async def get_followup(self, tenant_id: str, key: str, timeout: float) -> dict | None:
        resp = await self._send("GET", f"/v1/followups/{quote(key, safe='')}", timeout, params={"tenant_id": tenant_id})
        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise GatewayError("rate_limit", "gateway rate limit", _retry_after(resp), 429)
        if resp.status_code != 200:
            raise GatewayError("http", f"status {resp.status_code}", status=resp.status_code)
        try:
            body = resp.json()
        except ValueError:
            raise GatewayError("bad_response", "non-JSON receipt")
        if not isinstance(body, dict):
            raise GatewayError("bad_response", "receipt is not an object")
        return body

    async def create_followup(self, payload: dict, key: str, timeout: float) -> dict:
        """Idempotent write. Ambiguous failures (timeout/transport) are raised as-is: the caller must
        RECONCILE with get_followup() using the same key, never assume success or failure."""
        resp = await self._send("POST", "/v1/followups", timeout, json=payload, headers={"Idempotency-Key": key})
        if resp.status_code in (200, 201):
            try:
                body = resp.json()
            except ValueError:
                raise GatewayError("bad_response", "non-JSON receipt")
            if not isinstance(body, dict):
                raise GatewayError("bad_response", "receipt is not an object")
            return body
        if resp.status_code == 429:
            raise GatewayError("rate_limit", "gateway rate limit", _retry_after(resp), 429)
        if resp.status_code in (400, 409):
            raise GatewayError("conflict", f"gateway refused write (status {resp.status_code})", status=resp.status_code)
        raise GatewayError("http", f"status {resp.status_code}", status=resp.status_code)

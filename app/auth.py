"""Server-side credential -> (tenant, role) mapping. The tenant NEVER comes from the request."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass

from fastapi import Header

from app.errors import ApiError


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    role: str  # "reader" | "reviewer"
    key_id: str  # sha256(token)[:12]; identifies the approver in audit rows without storing the token


class AuthStore:
    def __init__(self, mapping: dict[str, dict]):
        self._m = {}
        for token, info in mapping.items():
            if info.get("role") not in ("reader", "reviewer") or not info.get("tenant_id"):
                raise ValueError("bad auth entry")
            self._m[token] = info

    def tokens(self) -> list[str]:
        return list(self._m)

    def lookup(self, header: str | None) -> Principal | None:
        if not header:
            return None
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        presented = parts[1].strip().encode()
        found = None
        for token, info in self._m.items():  # constant-time compare against each known token
            if hmac.compare_digest(presented, token.encode()):
                found = (token, info)
        if not found:
            return None
        token, info = found
        return Principal(info["tenant_id"], info["role"], hashlib.sha256(token.encode()).hexdigest()[:12])


_store: AuthStore | None = None


def get_auth_store() -> AuthStore:
    global _store
    if _store is None:
        from app.config import get_settings

        path = os.path.join(get_settings().data_dir, "auth.json")
        with open(path, "r", encoding="utf-8") as f:
            _store = AuthStore(json.load(f))
    return _store


async def get_principal(authorization: str | None = Header(default=None)) -> Principal:
    p = get_auth_store().lookup(authorization)
    if p is None:
        raise ApiError(401, "unauthorized", "missing or invalid credentials", {"WWW-Authenticate": "Bearer"})
    return p

"""Frozen action payload, canonicalisation, hash and external idempotency key.

Canonicalisation (documented in README): JSON of exactly
    {"payment_id", "reason", "tenant_id", "type"}
with keys sorted, separators (',', ':'), ensure_ascii=True, UTF-8 encoded; hash = SHA-256 hex (lowercase).
The tenant comes from the authenticated run, never from model text.
"""
from __future__ import annotations

import hashlib
import json
import uuid


def canonical_json(obj: dict) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def build_payload(tenant_id: str, payment_id: str, reason: str) -> dict:
    return {"type": "create_followup", "tenant_id": tenant_id, "payment_id": payment_id, "reason": reason}


def hash_canonical(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def new_action_id() -> str:
    return "a_" + uuid.uuid4().hex


def idempotency_key_for(action_id: str) -> str:
    # One stable key per action (<=128 chars). Never regenerated on retry, restart or re-approval.
    return "followup-" + action_id


def new_run_id() -> str:
    return "r_" + uuid.uuid4().hex

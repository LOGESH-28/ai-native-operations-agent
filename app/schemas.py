"""Request/result schemas. Everything from the network or from a model is untrusted input."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.errors import ApiError

MAX_BODY_BYTES = 64 * 1024
ID_RE = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)


def _check_id(v: str, max_len: int, what: str) -> str:
    if not (1 <= len(v) <= max_len) or ID_RE.fullmatch(v) is None:  # fullmatch: no trailing-newline hole
        raise ValueError(f"{what} must be 1-{max_len} ASCII letters, digits, '_' or '-'")
    return v


# ------------------------------------------------------------------ HTTP requests
class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str
    message: str
    payment_id: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _no_explicit_null(cls, data):
        # An absent payment_id is fine; an explicit JSON null is malformed and must be a 400.
        if isinstance(data, dict) and "payment_id" in data and data["payment_id"] is None:
            raise ValueError("payment_id must be a string when present (null is not allowed)")
        return data

    @field_validator("request_id")
    @classmethod
    def _rid(cls, v: str) -> str:
        return _check_id(v, 64, "request_id")

    @field_validator("message")
    @classmethod
    def _msg(cls, v: str) -> str:
        if not v:
            raise ValueError("message must be nonempty")
        if len(v) > 12000:  # len() counts Unicode code points
            raise ValueError("message too long")
        if "\x00" in v:  # PostgreSQL text cannot store NUL; reject instead of poisoning later work
            raise ValueError("message must not contain NUL")
        try:
            v.encode("utf-8")  # rejects lone surrogates that json.loads happily accepts
        except UnicodeEncodeError:
            raise ValueError("message is not valid Unicode")
        return v

    @field_validator("payment_id")
    @classmethod
    def _pid(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else _check_id(v, 64, "payment_id")


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action_id: str
    payload_hash: str

    @field_validator("action_id", "payload_hash")
    @classmethod
    def _nonempty(cls, v: str) -> str:
        if not v or len(v) > 256:
            raise ValueError("must be a nonempty string")
        return v


def _reject_constant(name: str):
    raise ValueError("non-finite number")


def parse_json_object(raw: bytes) -> dict:
    try:
        obj = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ApiError(400, "invalid_json", "body must be valid JSON")
    if not isinstance(obj, dict):
        raise ApiError(400, "invalid_body", "body must be a JSON object")
    return obj


def parse_model(cls, obj: dict):
    """`payment_id: null` is malformed (strict str), while an absent key is allowed."""
    try:
        return cls.model_validate(obj, strict=True)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, x['loc'])) or 'body'}: {x['msg']}" for x in e.errors(include_input=False))
        raise ApiError(400, "invalid_request", problems[:500])


def run_fingerprint(req: RunRequest) -> str:
    """Deterministic fingerprint of all business inputs. An absent payment_id is omitted from the
    document, so it is distinct from any present value (null is rejected earlier as malformed)."""
    doc = {"message": req.message}
    if req.payment_id is not None:
        doc["payment_id"] = req.payment_id
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


# --------------------------------------------------------------- model result schema
class Citation(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    document_id: str = Field(min_length=1, max_length=128)
    version: int
    quote: str = Field(min_length=1, max_length=1500)


class ProposedAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)  # exactly {type, payment_id, reason}
    type: Literal["create_followup"]
    payment_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=500)


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)  # unknown keys are dropped, never acted on
    route: Literal["payment_status", "policy_question", "needs_human"]
    answer: str = Field(min_length=1, max_length=8000)
    citations: list[Citation] = Field(default_factory=list, max_length=5)
    payment_status: Optional[Literal["held", "paid", "missing"]] = None
    proposed_action: Optional[ProposedAction] = None
    needs_human: bool

    @field_validator("answer")
    @classmethod
    def _answer(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("answer must not be blank")
        return v

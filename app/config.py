"""Central configuration. Everything comes from environment variables (see README)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit


def _str(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return default if v is None else v


def _float(name: str, default: float) -> float:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else float(v)


def _int(name: str, default: int) -> int:
    v = os.environ.get(name)
    return default if v is None or v.strip() == "" else int(v)


def _opt_float(name: str, default: float | None) -> float | None:
    v = os.environ.get(name)
    if v is None:
        return default
    return None if v.strip() == "" else float(v)


def _opt_int(name: str, default: int | None) -> int | None:
    v = os.environ.get(name)
    if v is None:
        return default
    return None if v.strip() == "" else int(v)


def to_async_url(url: str) -> str:
    """SQLAlchemy needs the driver name; the shared .env uses a plain postgresql:// URL."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+asyncpg://" + url[len(prefix):]
    return url


@dataclass(frozen=True)
class Settings:
    database_url: str
    kit_base_url: str
    kit_tool_token: str
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_mode: str  # "fixture" | "live"
    llm_temperature: float | None
    llm_max_tokens: int | None
    llm_json_mode: bool
    data_dir: str
    # --- per-run limits. Contract maxima are enforced with min() so env cannot raise them.
    max_model_calls: int
    max_tool_calls: int
    max_repairs: int
    model_call_timeout: float
    tool_call_timeout: float
    run_deadline: float
    # --- queue / worker
    lease_seconds: float
    heartbeat_seconds: float
    poll_seconds: float
    max_run_attempts: int
    max_exec_attempts: int
    max_queue_depth: int
    worker_concurrency: int

    @property
    def provider_label(self) -> str:
        """Host only: never log the full URL (it could carry a key in a query string)."""
        return urlsplit(self.llm_base_url).netloc or self.llm_base_url

    def secrets(self) -> list[str]:
        out = [self.llm_api_key, self.kit_tool_token, self.database_url]
        try:
            from app.auth import get_auth_store  # local import: avoids cycle

            out += get_auth_store().tokens()
        except Exception:  # auth file may be absent in unit contexts
            pass
        return [s for s in out if s and len(s) >= 6]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        database_url=_str(
            "DATABASE_URL",
            "postgresql://assessment_ai:local-assessment-only@db:5432/assessment_ai",
        ),
        kit_base_url=_str("KIT_BASE_URL") or _str("TOOL_BASE_URL", "http://kit:8091"),
        kit_tool_token=_str("KIT_TOOL_TOKEN") or _str("TOOL_API_KEY", "kit-tool-token"),
        llm_base_url=_str("LLM_BASE_URL", "http://kit:8091/v1"),
        llm_api_key=_str("LLM_API_KEY", "kit-model-token"),
        llm_model=_str("LLM_MODEL", "fixture"),
        llm_mode=_str("LLM_MODE", "fixture").lower(),
        llm_temperature=_opt_float("LLM_TEMPERATURE", 0.0),
        llm_max_tokens=_opt_int("LLM_MAX_TOKENS", 1024),
        llm_json_mode=_str("LLM_JSON_MODE", "0") in ("1", "true", "True"),
        data_dir=_str("DATA_DIR", "/assessment-data"),
        max_model_calls=min(6, _int("MAX_MODEL_CALLS", 6)),
        max_tool_calls=min(3, _int("MAX_TOOL_CALLS", 3)),
        max_repairs=min(1, _int("MAX_REPAIRS", 1)),
        model_call_timeout=min(10.0, _float("MODEL_CALL_TIMEOUT", 10.0)),
        tool_call_timeout=min(10.0, _float("TOOL_CALL_TIMEOUT", 10.0)),
        run_deadline=min(60.0, _float("RUN_DEADLINE_SECONDS", 60.0)),
        lease_seconds=_float("JOB_LEASE_SECONDS", 20.0),  # < 30s reclaim requirement
        heartbeat_seconds=_float("JOB_HEARTBEAT_SECONDS", 5.0),
        poll_seconds=_float("WORKER_POLL_SECONDS", 0.5),
        max_run_attempts=_int("MAX_RUN_ATTEMPTS", 4),
        max_exec_attempts=_int("MAX_EXEC_ATTEMPTS", 12),
        max_queue_depth=_int("MAX_QUEUE_DEPTH", 5000),
        worker_concurrency=_int("WORKER_CONCURRENCY", 4),
    )


def validate_llm_config(s: Settings) -> None:
    """Make the two modes explicit so fixture output can never be passed off as a real model."""
    if s.llm_mode not in ("fixture", "live"):
        raise RuntimeError("LLM_MODE must be 'fixture' or 'live'")
    looks_fixture = s.llm_model == "fixture" or "kit:8091" in s.llm_base_url
    if s.llm_mode == "live" and looks_fixture:
        raise RuntimeError(
            "LLM_MODE=live but LLM_MODEL/LLM_BASE_URL point at the kit fixture. "
            "Set a real provider or use LLM_MODE=fixture."
        )
    if s.llm_mode == "fixture" and not looks_fixture:
        raise RuntimeError(
            "LLM_MODE=fixture but LLM_* points at a real provider. Set LLM_MODE=live."
        )

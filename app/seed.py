"""Idempotent import of DATA_DIR/documents.json (full sync: the folder is the source of truth).

Run: `python -m app.seed`. Safe to repeat. Tenants/auth come from DATA_DIR/auth.json at runtime.
"""
from __future__ import annotations

import asyncio
import json
import os

from sqlalchemy import delete, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import get_settings
from app.db import dispose, session_factory
from app.models import Document

REQUIRED = {"tenant_id", "document_id", "version", "status", "authority", "title", "text"}


async def seed_documents(path: str | None = None) -> dict:
    path = path or os.path.join(get_settings().data_dir, "documents.json")
    with open(path, "r", encoding="utf-8") as f:
        docs = json.load(f)
    for d in docs:
        missing = REQUIRED - set(d)
        if missing:
            raise ValueError(f"document missing fields {sorted(missing)}")
    keys = [(d["tenant_id"], d["document_id"], d["version"]) for d in docs]
    async with session_factory()() as s, s.begin():
        for d in docs:
            row = {k: d[k] for k in REQUIRED}
            await s.execute(
                pg_insert(Document).values(**row).on_conflict_do_update(
                    index_elements=["tenant_id", "document_id", "version"],
                    set_={k: row[k] for k in ("status", "authority", "title", "text")},
                )
            )
        removed = 0
        if keys:
            res = await s.execute(delete(Document).where(tuple_(Document.tenant_id, Document.document_id, Document.version).not_in(keys)))
            removed = res.rowcount or 0
    return {"imported": len(docs), "removed_stale": removed, "source": path}


async def main() -> None:
    print(json.dumps(await seed_documents()))
    await dispose()


if __name__ == "__main__":
    asyncio.run(main())

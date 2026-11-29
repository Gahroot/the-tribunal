"""Preview or stage publicly sourced stakeholder roles in a LOCAL pilot only.

Never imports email addresses (including 'published' candidates) or schedules
outreach. Confirm current publication independently before linking an address
using the existing operator endpoint. Exact account names only; add-only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.models.enterprise_acquisition import EnterpriseAccount, EnterpriseStakeholder
from app.models.workspace import Workspace

WORKSPACE = "black-mountain-pilot"
ROLES = {"economic_buyer": "buyer", "gatekeeper": "unknown"}


async def run(path: Path, *, apply: bool) -> None:
    url = make_url(settings.database_url)
    if url.host not in {"localhost", "127.0.0.1"} or url.database != "aicrm":
        raise SystemExit("This importer only targets the local dev aicrm database")
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or len(rows) > 100:
        raise SystemExit("Expected a list of at most 100 pilot contacts")
    async with AsyncSessionLocal() as db:
        stmt = select(Workspace).where(Workspace.slug == WORKSPACE)
        ws = (await db.execute(stmt.with_for_update() if apply else stmt)).scalar_one()
        accounts = {
            a.name: a
            for a in (
                await db.scalars(
                    select(EnterpriseAccount).where(
                        EnterpriseAccount.workspace_id == ws.id,
                    )
                )
            ).all()
            if not a.excluded
        }
        existing = {
            (a, " ".join(n.casefold().split()))
            for a, n in (
                await db.execute(
                    select(
                        EnterpriseStakeholder.account_id,
                        EnterpriseStakeholder.name,
                    ).where(EnterpriseStakeholder.workspace_id == ws.id)
                )
            ).all()
        }
        counts = {"new": 0, "already_present": 0, "not_staged": 0, "emails_imported": 0}
        for row in rows:
            account = accounts.get(row["firm"])
            source = row.get("title_source_url") or ""
            name = " ".join(row["name"].split())
            u = urlsplit(source)
            if not account or not name or u.scheme != "https" or not u.hostname:
                counts["not_staged"] += 1
                continue
            key = (account.id, name.casefold())
            if key in existing:
                counts["already_present"] += 1
                continue
            if apply:
                role = row.get("role_in_deal") or "unknown"
                role = ROLES.get(role, role)
                db.add(
                    EnterpriseStakeholder(
                        workspace_id=ws.id,
                        account_id=account.id,
                        name=name[:255],
                        title=str(row.get("title") or "")[:255] or None,
                        role=role if role in {"buyer", "champion", "user"} else "unknown",
                        source_url=source[:1024],
                        confidence=0.5,
                    )
                )
            existing.add(key)
            counts["new"] += 1
        if apply:
            await db.commit()
    print(json.dumps({"workspace": WORKSPACE, "applied": apply, **counts}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--apply", action="store_true", help="Add missing names only")
    args = parser.parse_args()
    asyncio.run(run(args.path, apply=args.apply))

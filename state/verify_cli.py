"""Audit verification CLI: ``python -m state.verify_cli [--tenant T | --all]`` (design §18).

Recomputes each chain from stored rows. Prints tenant ids, counts and failure labels only: never
payloads. ``--all`` enumerates tenants with the schema owner's URL (DATABASE_ADMIN_URL); a single
tenant uses the least-privilege application URL under row-level security. Exit code 0 = all
chains intact, 1 = tampering or gap detected, 2 = usage or connection error.
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import text

from api.config import Settings
from state.audit import verify_chain
from state.db import make_engine


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="state.verify_cli")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--tenant")
    g.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    s = Settings()
    try:
        if args.all:
            if s.database_admin_url is None:
                print("DATABASE_ADMIN_URL is not configured", file=sys.stderr)
                return 2
            engine = make_engine(s.database_admin_url.get_secret_value(), pool_size=2)
            with engine.connect() as c:
                tenants = [
                    r[0] for r in c.execute(text("SELECT tenant_id FROM audit_heads ORDER BY 1"))
                ]
        else:
            if s.database_url is None:
                print("DATABASE_URL is not configured", file=sys.stderr)
                return 2
            engine = make_engine(s.database_url.get_secret_value(), pool_size=2)
            tenants = [args.tenant]
        failed = False
        if not tenants:
            print("no audit chains found")
        for t in tenants:
            r = verify_chain(engine, t)
            failed |= not r.ok
            detail = "" if r.ok else f" first_bad_seq={r.first_bad_seq} reason={r.reason}"
            print(f"{'OK  ' if r.ok else 'FAIL'} tenant={r.tenant_id} events={r.events}{detail}")
        return 1 if failed else 0
    except Exception as exc:  # report class only: messages may carry connection details
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

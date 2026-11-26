"""Engine and tenant-bound transactions.

``tenant_tx`` is the only way application code touches tenant tables. It binds the tenant to the
transaction with ``set_config('app.tenant_id', ..., true)`` (transaction local, so a pooled
connection can never carry one tenant's binding into another request). The row-level security
policies read that setting; with no binding they match nothing (fail closed).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, create_engine, text

from state.errors import TenantScopeError

TENANT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")  # contracts.base.TenantId
SYSTEM_TENANT = "_system"  # reserved for operator events; never accepted from a tenant caller


def make_engine(url: str, *, pool_size: int = 10) -> Engine:
    if not url.lower().startswith("postgresql"):
        raise ValueError("PostgreSQL only (design.md ADR-014)")
    return create_engine(url, pool_size=pool_size, max_overflow=pool_size, pool_pre_ping=True)


def check_tenant(tenant_id: str, *, allow_system: bool = False) -> str:
    if not isinstance(tenant_id, str) or not TENANT_RE.fullmatch(tenant_id):
        raise TenantScopeError("invalid_tenant_id")
    if tenant_id == SYSTEM_TENANT and not allow_system:
        raise TenantScopeError("reserved_tenant")
    return tenant_id


@contextmanager
def tenant_tx(
    engine: Engine, tenant_id: str, *, allow_system: bool = False
) -> Iterator[Connection]:
    check_tenant(tenant_id, allow_system=allow_system)
    with engine.begin() as conn:
        conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})
        yield conn

"""Tenant-scoped Redis keys (design.md §18: ``tenant_id`` in every Redis key)."""

from __future__ import annotations

import re
from uuid import UUID

from state.db import check_tenant

_PART = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")


def tenant_key(tenant_id: str, *parts: str | UUID) -> str:
    """``t:{tenant}:{part}:...``. Parts cannot contain ``:`` so a part can never forge a tenant."""
    check_tenant(tenant_id)
    segs = [str(p) for p in parts]
    if not segs or not all(_PART.fullmatch(s) for s in segs):
        raise ValueError("invalid key part")
    return ":".join(["t", tenant_id, *segs])

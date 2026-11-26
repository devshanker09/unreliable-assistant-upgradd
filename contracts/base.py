"""Shared contract building blocks (design.md §6).

Every contract model is strict and forbids unknown fields. Strict mode means values must already
have the right type; for data that arrives as JSON (JSON-RPC arguments), validate from JSON text
with ``validate_json_args`` so UUID/datetime strings are accepted exactly as the wire carries them.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, Any, TypeVar

from pydantic import BaseModel, ConfigDict, StringConstraints

TenantId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
GENESIS_HASH = "0" * 64  # prev_hash of the first audit event (design §6.3)

M = TypeVar("M", bound=BaseModel)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def validate_json_args(model: type[M], args: Mapping[str, Any]) -> M:
    """Validate JSON-decoded arguments strictly, in JSON mode (UUID/datetime as strings)."""
    return model.model_validate_json(json.dumps(args))

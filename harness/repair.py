"""Deterministic auto-repair of tool arguments (design.md §6.5).

Applied only after strict validation fails; the caller re-validates once. A repair never invents
data: it only rewrites a value that is already an unambiguous variant of the required form.
The rules are exactly the ones listed in §6.5; further rules must be added to the design first.

| Input     | Repaired to | Pattern          |
| SKU99     | SKU-099     | ^SKU-\\d{3}$     |
| lot 44    | LOT-00044   | ^LOT-\\d{5}$     |
| enum case/whitespace variants | the canonical enum value | exact enum |
"""

from __future__ import annotations

import copy
import re
from typing import Any

from pydantic import ValidationError

_SKU_PATTERN = r"^SKU-\d{3}$"
_LOT_PATTERN = r"^LOT-\d{5}$"
_SKU_VARIANT = re.compile(r"(?i)^\s*sku\s*-?\s*(\d{1,3})\s*$")
_LOT_VARIANT = re.compile(r"(?i)^\s*lot\s*-?\s*(\d{1,5})\s*$")
_QUOTED = re.compile(r"'([^']*)'")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s).casefold()


def _repair_value(error: dict[str, Any]) -> str | None:
    value = error.get("input")
    if not isinstance(value, str):
        return None
    ctx = error.get("ctx") or {}
    if error["type"] == "string_pattern_mismatch":
        pattern = ctx.get("pattern")
        if pattern == _SKU_PATTERN and (m := _SKU_VARIANT.match(value)):
            return f"SKU-{int(m.group(1)):03d}"
        if pattern == _LOT_PATTERN and (m := _LOT_VARIANT.match(value)):
            return f"LOT-{int(m.group(1)):05d}"
    if error["type"] == "literal_error":
        allowed = _QUOTED.findall(str(ctx.get("expected", "")))
        matches = [a for a in allowed if _norm(a) == _norm(value)]
        if len(matches) == 1:  # ambiguous variants are not repaired
            return matches[0]
    return None


def _set_path(root: Any, loc: tuple[str | int, ...], value: str) -> bool:
    node = root
    for key in loc[:-1]:
        try:
            node = node[key]
        except (KeyError, IndexError, TypeError):
            return False
    try:
        node[loc[-1]] = value
    except (KeyError, IndexError, TypeError):
        return False
    return True


def repair_args(args: dict[str, Any], exc: ValidationError) -> dict[str, Any] | None:
    """Return a repaired copy of ``args``, or None when nothing could be repaired.

    Every validation error must be repairable; a partial repair would only fail validation again
    and hide which field the caller got wrong.
    """
    repaired = copy.deepcopy(args)
    errors = exc.errors()
    if not errors:
        return None
    for err in errors:
        new = _repair_value(err)
        if new is None or not _set_path(repaired, tuple(err["loc"]), new):
            return None
    return repaired

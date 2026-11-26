"""Parse the 36 Blueprint KPIs from design.md section 14 at runtime (never hand-copied).

``design.md`` is locked; this module only reads it. Thresholds come straight from the table.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path

DESIGN_PATH = Path(__file__).resolve().parent.parent / "design.md"
EXPECTED_KPIS = 36

_SECTION = re.compile(r"^## 14\. .*?(?=^## 15\.)", re.MULTILINE | re.DOTALL)
_ROW = re.compile(r"^\|\s*(\d{2})\s*\|(.+)\|\s*$", re.MULTILINE)
_THRESHOLD = re.compile(r"^\s*(≥|≤)?\s*(\$)?\s*([\d,]+(?:\.\d+)?)\s*(%|ms|RPS)?")
_COMPARATORS = {"≥": ">=", "≤": "<=", None: "=="}  # a bare value ("100.0%") is an exact gate


@dataclass(frozen=True)
class Kpi:
    id: str  # "KPI-01"
    number: int
    stage: str
    name: str
    comparator: str  # ">=", "<=" or "==" (bare "100.0%")
    threshold: float
    unit: str  # "ms", "%", "RPS", "USD" or "" (dimensionless)
    measured_by: str
    raw_threshold: str

    def to_dict(self) -> dict:
        return asdict(self)

    def check(self, value: float) -> bool:
        if self.comparator == ">=":
            return value >= self.threshold
        if self.comparator == "<=":
            return value <= self.threshold
        return abs(value - self.threshold) < 1e-9


def parse_threshold(raw: str) -> tuple[str, float, str]:
    m = _THRESHOLD.match(raw)
    if not m:
        raise ValueError(f"cannot parse KPI threshold {raw!r}")
    sign, dollar, number, unit = m.groups()
    return _COMPARATORS[sign], float(number.replace(",", "")), "USD" if dollar else (unit or "")


def load_kpis(design_path: Path | str = DESIGN_PATH) -> list[Kpi]:
    text = Path(design_path).read_text()
    section = _SECTION.search(text)
    if not section:
        raise ValueError("design.md section 14 not found")
    kpis = []
    for m in _ROW.finditer(section.group(0)):
        cells = [c.strip() for c in m.group(2).split("|")]
        if len(cells) != 4:
            raise ValueError(f"KPI row {m.group(1)}: expected 4 cells, got {len(cells)}")
        stage, name, raw, by = cells
        comparator, threshold, unit = parse_threshold(raw)
        kpis.append(
            Kpi(f"KPI-{m.group(1)}", int(m.group(1)), stage, name, comparator, threshold, unit,
                by, raw)
        )
    numbers = [k.number for k in kpis]
    if numbers != list(range(1, EXPECTED_KPIS + 1)):
        raise ValueError(f"expected KPI 01..{EXPECTED_KPIS} in order, parsed {numbers}")
    return kpis

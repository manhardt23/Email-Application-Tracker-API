"""Each schedule event type keeps its own color, including the legend."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "frontend" / "src" / "pages" / "Schedule.tsx"

# Light-theme swatches. The dashboard has no dark theme; each foreground sits
# on its own pale background so the five types stay distinct on the stone page.
EXPECTED = {
    "interview": ("#4338ca", "#eef2ff", "#c7d2fe"),
    "assessment": ("#b45309", "#fff7ea", "#fde68a"),
    "application_due": ("#b91c1c", "#fef2f2", "#fecaca"),
    "task_due": ("#0f766e", "#f0fdfa", "#99f6e4"),
    "other": ("#6d28d9", "#f5f3ff", "#ddd6fe"),
}


def _style_block(page: str) -> str:
    return page.split("const TYPE_STYLE", 1)[1].split("type Draft", 1)[0]


def test_each_event_type_has_its_own_color():
    page = PAGE.read_text()
    block = _style_block(page)
    found = {}
    for event_type, colors in EXPECTED.items():
        match = re.search(
            rf'{event_type}: \{{ fg: "([^"]+)", bg: "([^"]+)", border: "([^"]+)" \}}',
            block,
        )
        assert match is not None, event_type
        found[event_type] = match.groups()
        assert found[event_type] == colors

    assert len({colors[0] for colors in found.values()}) == len(EXPECTED)
    assert len({colors[1] for colors in found.values()}) == len(EXPECTED)
    assert len({colors[2] for colors in found.values()}) == len(EXPECTED)
    assert found["assessment"] != found["interview"]
    assert found["task_due"] != found["interview"]
    assert found["application_due"] != found["interview"]
    assert found["other"] != found["interview"]


def test_legend_uses_the_same_type_styles():
    page = PAGE.read_text()
    legend = page.split('aria-label="Event types"', 1)[1].split("</div>", 1)[0]
    assert "Object.keys(TYPE_LABEL)" in legend
    assert "<TypePill" in legend
    for event_type in EXPECTED:
        assert f"{event_type}:" in page.split("const TYPE_LABEL", 1)[1].split("};", 1)[0]

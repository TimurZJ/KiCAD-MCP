"""The README's tool count is pinned to the server's registry.

The README advertises "N tools across M categories". That number is easy to let
drift when a tool is added (it already had), so this pins it to the two files the
MCP server actually loads: the tool registry
(``python/schemas/tool_schemas_mcp.json``) and the category index
(``python/schemas/tool_categories.json``). Add a tool and the failure tells you
the number the README should say -- the same self-correcting contract the README
itself claims (README.md, "The README's tool count is pinned to the registry by
a test").
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
TOOLS = ROOT / "python" / "schemas" / "tool_schemas_mcp.json"
CATEGORIES = ROOT / "python" / "schemas" / "tool_categories.json"

pytestmark = pytest.mark.unit

# "276 tools across 21 categories" -- the README's headline capability line.
_HEADLINE = re.compile(r"(\d+)\s+tools across\s+(\d+)\s+categories")
_REGISTERED = re.compile(r"(\d+)\s+tools registered")


def _registry_counts() -> "tuple[int, int]":
    tools = json.loads(TOOLS.read_text(encoding="utf-8"))
    categories = json.loads(CATEGORIES.read_text(encoding="utf-8"))["categories"]
    return len(tools), len(categories)


def test_readme_headline_matches_the_registry() -> None:
    match = _HEADLINE.search(README.read_text(encoding="utf-8"))
    assert match, "README is missing its 'N tools across M categories' headline"

    advertised_tools, advertised_categories = (int(g) for g in match.groups())
    registry_tools, registry_categories = _registry_counts()

    assert advertised_tools == registry_tools, (
        f"README says {advertised_tools} tools across categories; the registry has "
        f"{registry_tools}. Update the README's tool count."
    )
    assert (
        advertised_categories == registry_categories
    ), f"README says {advertised_categories} categories; there are {registry_categories}."


def test_readme_registered_count_matches_the_registry() -> None:
    """Every 'N tools registered' mention must equal the registry size too."""
    registry_tools, _ = _registry_counts()
    mentions = {int(m) for m in _REGISTERED.findall(README.read_text(encoding="utf-8"))}
    assert mentions, "README has no 'N tools registered' mention"
    assert mentions == {registry_tools}, (
        f"README 'tools registered' counts {sorted(mentions)} do not all equal the "
        f"registry size {registry_tools}"
    )

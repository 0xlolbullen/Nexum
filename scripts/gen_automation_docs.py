"""Regenerate the action and recipe tables in docs/AUTOMATION.md from the code registries.

Run ``uv run python scripts/gen_automation_docs.py`` after adding or changing an action or a
recipe. Only the two tables are rewritten; the prose around them is kept.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from nexum.automation import actions as actions_module
from nexum.automation.recipes import RECIPES
from nexum.models import TriggerType

DOC = Path(__file__).resolve().parent.parent / "docs" / "AUTOMATION.md"
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def describe_trigger(recipe: dict) -> str:
    config = recipe["trigger_config"]
    if recipe["trigger_type"] == TriggerType.EVENT:
        return f"`{config['event']}`"
    kind = config["kind"]
    if kind == "interval":
        return f"every {config['minutes']} min"
    if kind == "hourly":
        return f"hourly at :{int(config.get('minute', 0)):02d}"
    if kind == "daily":
        return f"daily at {config['at']} (company time)"
    if kind == "weekly":
        return (
            f"weekly on {WEEKDAYS[int(config.get('weekday', 0))]} at {config['at']} (company time)"
        )
    if kind == "monthly":
        return f"monthly on day {config.get('day', 1)} at {config['at']} (company time)"
    return kind


def actions_table() -> str:
    rows = ["| Action | Params | What it does |", "|---|---|---|"]
    for name in sorted(actions_module._REGISTRY):
        spec = actions_module._REGISTRY[name]
        params = ", ".join(f"`{key}`: {desc}" for key, desc in spec.params.items()) or "—"
        rows.append(f"| `{name}` | {params} | {spec.description} |")
    return "\n".join(rows)


def recipes_table() -> str:
    rows = ["| Key | Trigger | Actions | Saves/run |", "|---|---|---|---|"]
    for recipe in RECIPES:
        acts = ", ".join(f"`{a['type']}`" for a in recipe["actions"])
        key = f"`{recipe['key']}`" + ("" if recipe.get("enabled", True) else " (off by default)")
        rows.append(
            f"| {key} | {describe_trigger(recipe)} | {acts} | "
            f"{recipe.get('estimated_minutes_saved', 0)} min |"
        )
    return "\n".join(rows)


def replace_table(text: str, header: str, table: str) -> str:
    pattern = re.compile(re.escape(header) + r"\n(?:\|.*\n)+")
    if not pattern.search(text):
        sys.exit(f"table starting with {header!r} not found in {DOC}")
    return pattern.sub(table + "\n", text, count=1)


def main() -> None:
    text = DOC.read_text()
    text = replace_table(text, "| Action | Params | What it does |", actions_table())
    text = replace_table(text, "| Key | Trigger | Actions | Saves/run |", recipes_table())
    DOC.write_text(text)
    print(f"{len(actions_module._REGISTRY)} actions, {len(RECIPES)} recipes written to {DOC}")


if __name__ == "__main__":
    main()

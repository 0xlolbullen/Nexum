"""Structured (JSON-free) editing of rule conditions and actions.

The web editor posts one row per condition (``cond-<n>-field``, ``cond-<n>-op``,
``cond-<n>-value``) and one block per action (``act-<n>-type`` plus
``act-<n>-param-<name>``). These helpers turn those rows into the JSON the engine stores,
turn stored JSON back into rows, and describe rules in plain words.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from nexum.automation import actions as action_registry
from nexum.errors import ValidationError

OPERATOR_LABELS: dict[str, str] = {
    "eq": "equals",
    "ne": "does not equal",
    "gt": "is greater than",
    "gte": "is at least",
    "lt": "is less than",
    "lte": "is at most",
    "in": "is one of",
    "not_in": "is not one of",
    "contains": "contains",
    "startswith": "starts with",
    "is_null": "is empty",
    "not_null": "is set",
    "is_true": "is true",
    "is_false": "is false",
}
NO_VALUE_OPERATORS = frozenset({"is_null", "not_null", "is_true", "is_false"})
LIST_OPERATORS = frozenset({"in", "not_in"})

FIELD_SUGGESTIONS: tuple[str, ...] = (
    "event_name",
    "now.date",
    "now.hour",
    "now.minute",
    "now.weekday",
    "event.employee_id",
    "event.department_id",
    "event.shift_id",
    "event.period_id",
    "event.is_open",
    "event.source",
    "event.kind",
    "event.days",
    "employee.full_name",
    "employee.email",
    "employee.department",
    "shift.department",
    "shift.role_label",
    "shift.hours",
    "shift.status",
    "department.name",
    "request.kind",
    "request.days",
    "request.status",
    "shift_request.kind",
    "shift_request.status",
    "target.full_name",
    "period.label",
    "period.status",
)

_CONDITION_KEY = re.compile(r"^cond-(\d+)-(field|op|value)$")
_ACTION_KEY = re.compile(r"^act-(\d+)-(type|param-(.+))$")
_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


def has_builder_fields(form: Mapping[str, Any]) -> bool:
    return any(_CONDITION_KEY.match(key) or _ACTION_KEY.match(key) for key in form)


def parse_scalar(text: str) -> Any:
    """Numbers, booleans and null become typed values; anything else stays a string."""
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1]  # quoted: force a string such as "5"
    lowered = text.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if lowered in {"", "null", "none"}:
        return None
    if _NUMBER.match(text):
        return int(text) if "." not in text else float(text)
    return text


def parse_value(raw: str, op: str) -> Any:
    if op in NO_VALUE_OPERATORS:
        return None
    text = raw.strip()
    if op in LIST_OPERATORS:
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return parsed
        return [parse_scalar(part) for part in text.split(",") if part.strip()]
    return parse_scalar(text)


def format_value(value: Any) -> str:
    """The inverse of :func:`parse_value` for prefilled inputs."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ", ".join(format_value(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value)
    text = str(value)
    if _NUMBER.match(text) or text.lower() in {"true", "false", "null", "none"}:
        return f'"{text}"' if isinstance(value, str) else text
    return text


def raw_condition_rows(form: Mapping[str, Any]) -> list[dict[str, str]]:
    rows: dict[int, dict[str, str]] = {}
    for key, value in form.items():
        match = _CONDITION_KEY.match(key)
        if match:
            rows.setdefault(int(match[1]), {})[match[2]] = str(value)
    return [
        {
            "field": rows[i].get("field", "").strip(),
            "op": rows[i].get("op", "eq") or "eq",
            "value": rows[i].get("value", ""),
        }
        for i in sorted(rows)
    ]


def conditions_from_form(form: Mapping[str, Any]) -> list[dict[str, Any]]:
    conditions: list[dict[str, Any]] = []
    for row in raw_condition_rows(form):
        if not row["field"]:
            continue
        condition: dict[str, Any] = {"field": row["field"], "op": row["op"]}
        if row["op"] not in NO_VALUE_OPERATORS:
            condition["value"] = parse_value(row["value"], row["op"])
        conditions.append(condition)
    if str(form.get("conditions_match", "all")) == "any" and len(conditions) > 1:
        return [{"any": conditions}]
    return conditions


_TYPE_WORDS = frozenset({"int", "float", "bool", "list"})
_DEFAULT_NUMBER = re.compile(r"default:?\s*(-?\d+(?:\.\d+)?)\b", re.IGNORECASE)
_UNIT_WORDS = re.compile(r"\b(days?|hours?|minutes?|seconds?|window|offset)\b", re.IGNORECASE)


def param_kind(description: str) -> str:
    """Infer how to type a parameter from its description.

    Descriptions start with a type word ("int (default 7)"), name a unit ("look-back window
    (default 3)", "seconds") or describe text ("template", addresses, URLs). "int or template"
    becomes ``int_or_text``: a whole number when one is given, otherwise the text as typed.
    """
    text = description.strip().lower()
    head = re.split(r"[\s(:]", text, maxsplit=1)[0]
    if head in _TYPE_WORDS:
        return "int_or_text" if head == "int" and " or template" in text else head
    if "template" in text or "address" in text or text.startswith("http"):
        return "text"
    match = _DEFAULT_NUMBER.search(text)
    if match:
        return "float" if "." in match[1] else "int"
    if _UNIT_WORDS.search(text):
        return "number"
    return "text"


_ENUM = re.compile(r"^([a-z_]+(?:\|[a-z_]+)+)(?:\s|\(|$)", re.IGNORECASE)


def param_options(description: str) -> list[str] | None:
    """Choices for a parameter described as alternatives ("admin|manager (default manager)")."""
    match = _ENUM.match(description.strip())
    return match[1].split("|") if match else None


def coerce_param(description: str, raw: str) -> Any:
    """Type a parameter value from its description (see :func:`param_kind`)."""
    text = raw.strip()
    kind = param_kind(description)
    is_int = re.fullmatch(r"-?\d+", text) is not None
    if kind == "int" or (kind == "number" and is_int):
        if not is_int:
            raise ValueError(f"'{text}' is not a whole number")
        return int(text)
    if kind in {"float", "number"}:
        if not _NUMBER.match(text):
            raise ValueError(f"'{text}' is not a number")
        return float(text)
    if kind == "int_or_text":
        return int(text) if is_int else text
    if kind == "bool":
        return text.lower() in {"1", "true", "yes", "on"}
    if kind == "list":
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                return parsed
        return [part.strip() for part in text.split(",") if part.strip()]
    return text


def raw_action_rows(form: Mapping[str, Any]) -> list[dict[str, Any]]:
    blocks: dict[int, dict[str, Any]] = {}
    for key, value in form.items():
        match = _ACTION_KEY.match(key)
        if not match:
            continue
        block = blocks.setdefault(int(match[1]), {"type": "", "params": {}})
        if match[2] == "type":
            block["type"] = str(value).strip()
        else:
            block["params"][match[3]] = str(value)
    return [blocks[i] for i in sorted(blocks)]


def actions_from_form(form: Mapping[str, Any]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for block in raw_action_rows(form):
        if not block["type"]:
            continue
        spec = action_registry.get_action(block["type"])
        params: dict[str, Any] = {}
        for name, raw in block["params"].items():
            if not str(raw).strip():
                continue  # blank means "use the default"
            if name not in spec.params:  # kept as typed so rules made elsewhere survive an edit
                params[name] = parse_scalar(str(raw))
                continue
            try:
                params[name] = coerce_param(spec.params[name], str(raw))
            except ValueError as exc:
                raise ValidationError(f"{spec.name}.{name}: {exc}") from exc
        entry: dict[str, Any] = {"type": spec.name}
        if params:
            entry["params"] = params
        actions.append(entry)
    return actions


def condition_rows(conditions: Sequence[Any] | None) -> tuple[list[dict[str, str]], str, bool]:
    """Rows for the editor plus the match mode; ``False`` when nesting needs the JSON view."""
    items: Sequence[Any] = conditions or []
    match = "all"
    if len(items) == 1 and isinstance(items[0], dict) and set(items[0]) == {"any"}:
        items = items[0]["any"]
        match = "any"
    rows: list[dict[str, str]] = []
    for condition in items:
        if not isinstance(condition, dict) or {"any", "all", "not"} & set(condition):
            return [], "all", False
        rows.append(
            {
                "field": str(condition.get("field", "")),
                "op": str(condition.get("op", "eq")),
                "value": format_value(condition.get("value")),
            }
        )
    return rows, match, True


def action_rows(actions: Sequence[Any] | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in actions or []:
        if not isinstance(entry, dict):
            continue
        params = entry.get("params") or {}
        rows.append(
            {
                "type": str(entry.get("type", "")),
                "params": {str(k): format_value(v) for k, v in params.items()},
            }
        )
    return rows


def describe_condition(condition: Mapping[str, Any]) -> str:
    if "any" in condition:
        return "any of: " + "; ".join(describe_condition(c) for c in condition["any"])
    if "all" in condition:
        return "all of: " + "; ".join(describe_condition(c) for c in condition["all"])
    if "not" in condition:
        return f"not ({describe_condition(condition['not'])})"
    op = str(condition.get("op", "eq"))
    label = OPERATOR_LABELS.get(op, op)
    field = str(condition.get("field", "?"))
    if op in NO_VALUE_OPERATORS:
        return f"{field} {label}"
    return f"{field} {label} {format_value(condition.get('value')) or '(empty)'}"


def describe_conditions(conditions: Sequence[Any] | None) -> list[str]:
    return [describe_condition(c) for c in conditions or [] if isinstance(c, Mapping)]


def describe_actions(actions: Sequence[Any] | None) -> list[str]:
    lines: list[str] = []
    for entry in actions or []:
        if not isinstance(entry, Mapping):
            continue
        params = entry.get("params") or {}
        text = ", ".join(f"{key} = {format_value(value)}" for key, value in params.items())
        lines.append(f"{entry.get('type', '?')}" + (f" ({text})" if text else ""))
    return lines

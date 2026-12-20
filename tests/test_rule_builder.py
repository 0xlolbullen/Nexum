"""The JSON-free rule builder: form rows <-> stored JSON, and the web editor around it."""

import pytest
from fastapi.testclient import TestClient

from nexum.automation import builder
from nexum.errors import ValidationError
from tests.conftest import Company, post
from tests.test_web import page, web_login


def test_scalar_and_list_values() -> None:
    assert builder.parse_scalar("5") == 5 and builder.parse_scalar("2.5") == 2.5
    assert builder.parse_scalar("true") is True and builder.parse_scalar("False") is False
    assert builder.parse_scalar("") is None and builder.parse_scalar("null") is None
    assert builder.parse_scalar("template") == "template" and builder.parse_scalar('"5"') == "5"
    assert builder.parse_value("a, b ,3", "in") == ["a", "b", 3]
    assert builder.parse_value('["x", 1]', "not_in") == ["x", 1]
    assert builder.parse_value("anything", "is_true") is None
    assert builder.format_value([1, "b", True]) == "1, b, true"
    assert builder.format_value("5") == '"5"' and builder.format_value(5) == "5"
    assert builder.format_value(None) == "" and builder.format_value({"a": 1}) == '{"a": 1}'
    # round trip keeps types
    for value in (5, 2.5, True, None, "text", "5", ["a", 1]):
        op = "in" if isinstance(value, list) else "eq"
        assert builder.parse_value(builder.format_value(value), op) == value


def test_conditions_from_form_and_back() -> None:
    form = {
        "cond-0-field": "event.is_open",
        "cond-0-op": "is_true",
        "cond-0-value": "ignored",
        "cond-2-field": "request.days",
        "cond-2-op": "gte",
        "cond-2-value": "3",
        "cond-1-field": "",  # blank rows are skipped
        "cond-1-op": "eq",
        "cond-3-field": "request.kind",
        "cond-3-op": "in",
        "cond-3-value": "sick, vacation",
    }
    conditions = builder.conditions_from_form(form)
    assert conditions == [
        {"field": "event.is_open", "op": "is_true"},
        {"field": "request.days", "op": "gte", "value": 3},
        {"field": "request.kind", "op": "in", "value": ["sick", "vacation"]},
    ]
    rows, match, ok = builder.condition_rows(conditions)
    assert ok and match == "all" and rows[1] == {"field": "request.days", "op": "gte", "value": "3"}
    assert rows[2]["value"] == "sick, vacation"
    any_form = {**form, "conditions_match": "any"}
    grouped = builder.conditions_from_form(any_form)
    assert grouped == [{"any": conditions}]
    rows, match, ok = builder.condition_rows(grouped)
    assert ok and match == "any" and len(rows) == 3
    nested = [{"not": {"field": "now.weekday", "op": "lt", "value": 5}}]
    assert builder.condition_rows(nested) == ([], "all", False)
    assert builder.conditions_from_form({"name": "x"}) == []
    assert not builder.has_builder_fields({"name": "x", "actions": "[]"})
    assert builder.has_builder_fields({"act-0-type": "log"})


def test_actions_from_form_types_params() -> None:
    form = {
        "act-1-type": "notify_role",
        "act-1-param-role": "manager",
        "act-1-param-title": "Heads up {event_name}",
        "act-1-param-body": "",  # blank -> default
        "act-0-type": "auto_assign_open_shifts",
        "act-0-param-days": "10",
        "act-0-param-weeks_ahead": "",
        "act-2-type": "auto_approve_shift_requests",
        "act-2-param-kinds": "claim, drop",
        "act-3-type": "",
    }
    actions = builder.actions_from_form(form)
    assert actions == [
        {"type": "auto_assign_open_shifts", "params": {"days": 10}},
        {"type": "notify_role", "params": {"role": "manager", "title": "Heads up {event_name}"}},
        {"type": "auto_approve_shift_requests", "params": {"kinds": ["claim", "drop"]}},
    ]
    rows = builder.action_rows(actions)
    assert rows[0] == {"type": "auto_assign_open_shifts", "params": {"days": "10"}}
    # parameters the spec does not declare survive a round trip, typed as written
    extra = builder.actions_from_form({"act-0-type": "log", "act-0-param-custom": "7"})
    assert extra == [{"type": "log", "params": {"custom": 7}}]
    with pytest.raises(ValidationError, match="days"):
        builder.actions_from_form(
            {"act-0-type": "auto_assign_open_shifts", "act-0-param-days": "x"}
        )
    with pytest.raises(ValidationError):
        builder.actions_from_form({"act-0-type": "no_such_action"})
    assert builder.coerce_param("float (default: settings threshold)", "41.5") == 41.5
    assert builder.coerce_param("list of claim|drop|transfer", '["claim"]') == ["claim"]
    assert builder.coerce_param("template", "7") == "7"
    assert builder.coerce_param("bool", "yes") is True
    assert builder.coerce_param("window length in days from now (default 7)", "10") == 10
    assert (
        builder.coerce_param("seconds", "2.5") == 2.5 and builder.coerce_param("seconds", "3") == 3
    )
    assert builder.coerce_param("int or template", "5") == 5
    assert builder.coerce_param("int or template", "{event.employee_id}") == "{event.employee_id}"
    assert builder.coerce_param("comma separated addresses", "a@x.se, b@x.se") == "a@x.se, b@x.se"
    assert builder.coerce_param("role to notify (default manager)", "admin") == "admin"
    with pytest.raises(ValueError):
        builder.coerce_param("look-back window (default 3)", "soon")


def test_descriptions() -> None:
    conditions = [
        {"field": "event.is_open", "op": "is_true"},
        {
            "any": [
                {"field": "request.days", "op": "gte", "value": 3},
                {"not": {"field": "x", "op": "eq", "value": "y"}},
            ]
        },
    ]
    assert builder.describe_conditions(conditions) == [
        "event.is_open is true",
        "any of: request.days is at least 3; not (x equals y)",
    ]
    actions = [{"type": "log", "params": {"message": "hi"}}, {"type": "compute_current_payroll"}]
    assert builder.describe_actions(actions) == ["log (message = hi)", "compute_current_payroll"]
    assert builder.param_options("admin|manager (default manager)") == ["admin", "manager"]
    assert builder.param_options("info|warning|critical") == ["info", "warning", "critical"]
    assert builder.param_options("list of claim|drop|transfer") is None
    assert builder.param_options("int or template") is None


def test_rule_editor_without_json(client: TestClient, company: Company) -> None:
    web_login(client, "admin@nexum.test")
    html = page(client, "/automations/new")
    assert 'name="act-0-type"' in html and 'data-params-template="notify_role"' in html
    assert 'list="field-suggestions"' in html and "Advanced: edit as JSON" in html
    r = post(
        client,
        "/automations/new",
        {
            "name": "Long leave requests",
            "trigger_type": "event",
            "event": "timeoff.requested",
            "conditions_match": "all",
            "cond-0-field": "request.days",
            "cond-0-op": "gte",
            "cond-0-value": "3",
            "cond-1-field": "request.kind",
            "cond-1-op": "in",
            "cond-1-value": "vacation, parental",
            "act-0-type": "notify_role",
            "act-0-param-role": "manager",
            "act-0-param-title": "Long leave: {employee.full_name}",
            "act-0-param-body": "",
            "act-1-type": "log",
            "act-1-param-message": "checked {request.id}",
            "estimated_minutes_saved": "4",
            "enabled": "1",
        },
    )
    assert r.status_code == 303, r.text
    url = r.headers["location"]
    detail = page(client, url)
    assert (
        "request.days is at least 3" in detail
        and "request.kind is one of vacation, parental" in detail
    )
    assert "<code>notify_role</code>" in detail and "role = manager" in detail
    assert "title = Long leave: {employee.full_name}" in detail
    edit = page(client, f"{url}/edit")
    assert 'name="cond-1-value" value="vacation, parental"' in edit
    assert 'name="act-0-param-link"' in edit  # declared but unset parameters are offered
    assert 'name="act-0-param-title" value="Long leave: {employee.full_name}"' in edit
    assert '<select name="act-0-param-role"' in edit and '<option value="manager" selected' in edit
    assert 'name="act-1-param-message" value="checked {request.id}"' in edit
    assert (
        'name="use_json" value="1" >' in edit or 'name="use_json" value="1">' in edit
    )  # not preselected
    # a bad parameter re-renders the builder with the rows kept
    r = post(
        client,
        f"{url}/edit",
        {
            "name": "Long leave requests",
            "trigger_type": "event",
            "event": "timeoff.requested",
            "cond-0-field": "request.days",
            "cond-0-op": "gte",
            "cond-0-value": "3",
            "act-0-type": "auto_assign_open_shifts",
            "act-0-param-days": "soon",
        },
    )
    assert r.status_code == 422 and "auto_assign_open_shifts.days" in r.text
    assert (
        'name="act-0-param-days" value="soon"' in r.text
        and 'name="cond-0-value" value="3"' in r.text
    )
    # the JSON view still works and wins when asked for
    r = post(
        client,
        f"{url}/edit",
        {
            "name": "Long leave requests",
            "trigger_type": "event",
            "event": "timeoff.requested",
            "cond-0-field": "request.days",
            "cond-0-op": "gte",
            "cond-0-value": "3",
            "act-0-type": "log",
            "use_json": "1",
            "conditions": '[{"not": {"field": "now.weekday", "op": "lt", "value": 5}}]',
            "actions": '[{"type": "log", "params": {"message": "weekend"}}]',
        },
    )
    assert r.status_code == 303
    detail = page(client, url)
    assert "not (now.weekday is less than 5)" in detail and "message = weekend" in detail
    edit = page(client, f"{url}/edit")
    assert "use nesting" in edit and 'name="use_json" value="1" checked' in edit

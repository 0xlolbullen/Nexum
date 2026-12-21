"""The ``/metrics`` endpoint and the request accounting behind it."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from nexum.automation import AutomationEngine
from nexum.config import reset_settings_cache
from nexum.services import metrics
from tests.conftest import Company, post
from tests.test_web import web_login


def lines(client: TestClient) -> list[str]:
    response = client.get("/metrics")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    return response.text.splitlines()


def test_metrics_need_an_admin_or_the_token(
    client: TestClient, company: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    metrics.registry.reset()
    assert client.get("/metrics").status_code == 401
    web_login(client, "mgr@nexum.test")
    assert client.get("/metrics").status_code == 401  # managers cannot scrape
    post(client, "/logout")
    web_login(client, "admin@nexum.test")
    assert client.get("/dashboard").status_code == 200
    body = lines(client)
    assert 'nexum_info{version="' in body[2]
    assert "nexum_uptime_seconds " in "\n".join(body)
    assert 'nexum_http_requests_total{method="GET",route="/dashboard",status="200"} 1' in body
    assert 'nexum_http_requests_total{method="GET",route="/metrics",status="401"} 2' in body
    assert 'nexum_http_requests_total{method="POST",route="/login",status="303"} 2' in body
    assert "nexum_automation_ticker_running 0" in body
    assert "nexum_employees_active 3" in body
    assert 'nexum_pending_approvals{kind="time_off"} 0' in body
    assert 'nexum_pending_approvals{kind="time_entries"} 0' in body
    assert 'nexum_automation_rules{enabled="true"} 0' in body
    assert "nexum_automation_last_run_timestamp_seconds 0" in body
    buckets = [
        line
        for line in body
        if line.startswith('nexum_http_request_duration_seconds_bucket{route="/dashboard"')
    ]
    counts = [int(line.rsplit(" ", 1)[1]) for line in buckets]
    assert counts == sorted(counts) and counts[-1] == 1 and buckets[-1].endswith('le="+Inf"} 1')
    assert 'nexum_http_request_duration_seconds_count{route="/dashboard"} 1' in body
    # the token works without a session; a wrong token does not
    post(client, "/logout")
    monkeypatch.setenv("NEXUM_METRICS_TOKEN", "scrape-me")
    reset_settings_cache()
    assert client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 401
    ok = client.get("/metrics", headers={"Authorization": "Bearer scrape-me"})
    assert ok.status_code == 200 and "nexum_http_requests_in_progress 1" in ok.text


def test_metrics_reflect_automation_runs(
    client: TestClient,
    company: Company,
    recipes: None,
    engine: AutomationEngine,
    session: Session,
) -> None:
    from nexum.models import AutomationRule

    rule = session.query(AutomationRule).filter_by(key="daily-cover").one()
    engine.run_rule_id(rule.id, manual=True)
    web_login(client, "admin@nexum.test")
    body = "\n".join(lines(client))
    assert 'nexum_automation_runs_total{status="success"} 1' in body
    assert 'nexum_automation_rules{enabled="true"}' in body
    assert "nexum_automation_last_run_timestamp_seconds 1" in body  # a real epoch, not 0


def test_route_labels_and_quiet_paths(
    client: TestClient, company: Company, caplog: pytest.LogCaptureFixture
) -> None:
    metrics.registry.reset()
    caplog.set_level(logging.INFO, logger="nexum.access")
    assert client.get("/healthz").status_code == 200
    assert client.get("/no/such/page").status_code == 404
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/login").status_code == 200
    messages = [record.getMessage() for record in caplog.records if record.name == "nexum.access"]
    assert not any("/healthz" in m for m in messages)
    assert any("GET /login -> 200" in m for m in messages)
    web_login(client, "admin@nexum.test")
    assert client.get(f"/employees/{company.eva.id}").status_code == 200
    body = lines(client)
    assert 'nexum_http_requests_total{method="GET",route="unmatched",status="404"} 1' in body
    assert 'nexum_http_requests_total{method="GET",route="/static",status="200"} 1' in body
    assert 'nexum_http_requests_total{method="GET",route="/healthz",status="200"} 1' in body
    assert 'route="/employees/{employee_id}",status="200"} 1' in "\n".join(body)


def test_registry_and_rendering_details() -> None:
    registry = metrics.Registry()
    registry.start()
    registry.finish("GET", "/x", 200, 0.003)
    registry.finish("GET", "/x", 500, 0.3)
    registry.finish("GET", "/x", 200, 42.0)
    snap = registry.snapshot()
    assert snap.in_progress == 0 and snap.counts["/x"] == 3
    assert snap.buckets["/x"][0] == 1 and snap.buckets["/x"][-1] == 1
    assert snap.requests[("GET", "/x", "500")] == 1
    assert (
        metrics._labels({"a": 'q"uote', "b": "back\\slash"}) == '{a="q\\"uote",b="back\\\\slash"}'
    )
    assert metrics._number(3) == "3" and metrics._number(0.25) == "0.25"
    assert metrics._number(2.0) == "2" and metrics._number(1 / 3) == "0.333333"
    assert metrics.route_label({"path": "/static/app.js"}) == "/static"
    assert metrics.route_label({"path": "/nope"}) == "unmatched"

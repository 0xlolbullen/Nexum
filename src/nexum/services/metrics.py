"""Prometheus text-format metrics without a client library.

The request middleware records request counts and latencies per route template; automation
and workload gauges are read from the database when ``/metrics`` is scraped.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nexum.models import (
    AutomationRule,
    AutomationRun,
    Employee,
    ShiftRequest,
    ShiftRequestStatus,
    TimeEntry,
    TimeEntryStatus,
    TimeOffRequest,
    TimeOffStatus,
)

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


@dataclass
class Snapshot:
    started_at: float
    in_progress: int
    requests: dict[tuple[str, str, str], int] = field(default_factory=dict)
    buckets: dict[str, list[int]] = field(default_factory=dict)
    sums: dict[str, float] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)


class Registry:
    """Thread-safe counters for the HTTP layer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.started_at = time.time()
            self.in_progress = 0
            self.requests: dict[tuple[str, str, str], int] = {}
            self.buckets: dict[str, list[int]] = {}
            self.sums: dict[str, float] = {}
            self.counts: dict[str, int] = {}

    def start(self) -> None:
        with self._lock:
            self.in_progress += 1

    def finish(self, method: str, route: str, status: int, seconds: float) -> None:
        with self._lock:
            self.in_progress = max(0, self.in_progress - 1)
            key = (method, route, str(status))
            self.requests[key] = self.requests.get(key, 0) + 1
            histogram = self.buckets.setdefault(route, [0] * (len(BUCKETS) + 1))
            for index, bound in enumerate(BUCKETS):
                if seconds <= bound:
                    histogram[index] += 1
                    break
            else:
                histogram[-1] += 1
            self.sums[route] = self.sums.get(route, 0.0) + seconds
            self.counts[route] = self.counts.get(route, 0) + 1

    def snapshot(self) -> Snapshot:
        with self._lock:
            return Snapshot(
                started_at=self.started_at,
                in_progress=self.in_progress,
                requests=dict(self.requests),
                buckets={route: list(counts) for route, counts in self.buckets.items()},
                sums=dict(self.sums),
                counts=dict(self.counts),
            )


registry = Registry()

Sample = tuple[dict[str, str], float | int]
Metric = tuple[str, str, str, list[Sample]]


def route_label(scope: Mapping[str, Any]) -> str:
    """The matched route's template (``/automations/{rule_id}``), never the raw path.

    FastAPI records the effective route (prefix included) under ``scope["fastapi"]``; the
    plain Starlette route is the fallback, then the endpoint's existence.
    """
    path = str(scope.get("path", ""))
    if path.startswith("/static/"):
        return "/static"
    fastapi_scope = scope.get("fastapi")
    context = (
        fastapi_scope.get("effective_route_context") if isinstance(fastapi_scope, dict) else None
    )
    template = getattr(context, "path", None) or getattr(scope.get("route"), "path", None)
    if template:
        return str(template)
    return "other" if scope.get("endpoint") is not None else "unmatched"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(labels: Mapping[str, str]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{key}="{_escape(str(value))}"' for key, value in labels.items())
    return "{" + inner + "}"


def _number(value: float | int) -> str:
    if isinstance(value, int):
        return str(value)
    return f"{value:.6f}".rstrip("0").rstrip(".") if value != int(value) else str(int(value))


def _metric(
    out: list[str],
    name: str,
    kind: str,
    help_text: str,
    samples: Iterable[tuple[Mapping[str, str], float | int]],
) -> None:
    out.append(f"# HELP {name} {help_text}")
    out.append(f"# TYPE {name} {kind}")
    for labels, value in samples:
        out.append(f"{name}{_labels(labels)} {_number(value)}")


def _histogram(out: list[str], snap: Snapshot) -> None:
    name = "nexum_http_request_duration_seconds"
    out.append(f"# HELP {name} Request latency by route template.")
    out.append(f"# TYPE {name} histogram")
    for route in sorted(snap.buckets):
        cumulative = 0
        bounds = [str(bound) for bound in BUCKETS] + ["+Inf"]
        for bound, count in zip(bounds, snap.buckets[route], strict=True):
            cumulative += count
            out.append(f'{name}_bucket{{route="{_escape(route)}",le="{bound}"}} {cumulative}')
        out.append(f'{name}_sum{{route="{_escape(route)}"}} {_number(snap.sums[route])}')
        out.append(f'{name}_count{{route="{_escape(route)}"}} {snap.counts[route]}')


def _count(session: Session, statement: Any) -> int:
    return int(session.scalar(statement) or 0)


def database_samples(session: Session) -> list[Metric]:
    """Gauges read from the database: automation state and the approval backlog."""
    enabled = _count(
        session, select(func.count(AutomationRule.id)).where(AutomationRule.enabled.is_(True))
    )
    total = _count(session, select(func.count(AutomationRule.id)))
    runs = session.execute(
        select(AutomationRun.status, func.count(AutomationRun.id)).group_by(AutomationRun.status)
    ).all()
    minutes = _count(session, select(func.sum(AutomationRun.minutes_saved)))
    last_run = session.scalar(select(func.max(AutomationRun.started_at)))
    if last_run is not None and last_run.tzinfo is None:
        last_run = last_run.replace(tzinfo=UTC)
    employees = _count(session, select(func.count(Employee.id)).where(Employee.is_active.is_(True)))
    pending = {
        "time_off": _count(
            session,
            select(func.count(TimeOffRequest.id)).where(
                TimeOffRequest.status == TimeOffStatus.PENDING
            ),
        ),
        "time_entries": _count(
            session,
            select(func.count(TimeEntry.id)).where(TimeEntry.status == TimeEntryStatus.SUBMITTED),
        ),
        "shift_requests": _count(
            session,
            select(func.count(ShiftRequest.id)).where(
                ShiftRequest.status == ShiftRequestStatus.PENDING
            ),
        ),
    }
    return [
        (
            "nexum_automation_rules",
            "gauge",
            "Automation rules by state.",
            [({"enabled": "true"}, enabled), ({"enabled": "false"}, total - enabled)],
        ),
        (
            "nexum_automation_runs_total",
            "counter",
            "Rule runs recorded in the database, by outcome.",
            [({"status": str(status.value)}, int(count)) for status, count in sorted(runs)],
        ),
        (
            "nexum_automation_minutes_saved_total",
            "counter",
            "Estimated minutes saved by productive rule runs.",
            [({}, minutes)],
        ),
        (
            "nexum_automation_last_run_timestamp_seconds",
            "gauge",
            "When a rule last ran (0 when never).",
            [({}, last_run.timestamp() if last_run is not None else 0)],
        ),
        ("nexum_employees_active", "gauge", "Active employee records.", [({}, employees)]),
        (
            "nexum_pending_approvals",
            "gauge",
            "Items waiting for a manager's decision.",
            [({"kind": kind}, value) for kind, value in pending.items()],
        ),
    ]


def render(session: Session, *, version: str, ticker_running: bool) -> str:
    snap = registry.snapshot()
    out: list[str] = []
    _metric(out, "nexum_info", "gauge", "Build information.", [({"version": version}, 1)])
    _metric(
        out,
        "nexum_uptime_seconds",
        "gauge",
        "Seconds since the process started.",
        [({}, time.time() - snap.started_at)],
    )
    _metric(
        out,
        "nexum_http_requests_in_progress",
        "gauge",
        "Requests being handled right now.",
        [({}, snap.in_progress)],
    )
    _metric(
        out,
        "nexum_http_requests_total",
        "counter",
        "Requests by method, route template and status.",
        [
            ({"method": method, "route": route, "status": status}, count)
            for (method, route, status), count in sorted(snap.requests.items())
        ],
    )
    _histogram(out, snap)
    _metric(
        out,
        "nexum_automation_ticker_running",
        "gauge",
        "1 when the background ticker thread is alive.",
        [({}, 1 if ticker_running else 0)],
    )
    for name, kind, help_text, samples in database_samples(session):
        _metric(out, name, kind, help_text, samples)
    return "\n".join(out) + "\n"

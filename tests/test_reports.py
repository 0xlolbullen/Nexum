"""Insights: labour cost vs budget, absence, coverage heatmap, exports, digest e-mail, charts."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from nexum.automation import AutomationEngine
from nexum.models import AutomationRule, RunStatus, ShiftStatus, TimeOffKind, TriggerType
from nexum.services import mailer, payroll, people, reports, scheduling
from nexum.web import charts
from tests.conftest import MONDAY, Company, login, post

AS_OF = date(2026, 9, 15)


def published(session: Session, company: Company, employee, start: datetime, hours: int):
    return scheduling.create_shift(
        session,
        department=company.department,
        starts_at=start,
        ends_at=start + timedelta(hours=hours),
        employee=employee,
        status=ShiftStatus.PUBLISHED,
    )


def test_month_starts_and_labels() -> None:
    months = reports.month_starts(date(2026, 3, 15), 4)
    assert months == [date(2025, 12, 1), date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)]
    assert reports.month_label(date(2026, 3, 1)) == "Mar 2026"


def test_labour_cost_estimates_then_uses_stored_payslips(
    session: Session, company: Company
) -> None:
    published(session, company, company.eva, datetime(2026, 9, 7, 8, tzinfo=UTC), 8)  # 1680
    published(session, company, company.eva, datetime(2026, 8, 10, 8, tzinfo=UTC), 4)  # 840
    company.department.monthly_budget = Decimal("40000")
    session.commit()
    report = reports.labour_cost(session, months=3, as_of=AS_OF)
    assert report.months == [date(2026, 7, 1), date(2026, 8, 1), date(2026, 9, 1)]
    sept = report.cell(date(2026, 9, 1), company.department.id)
    assert sept is not None and sept.estimated and sept.headcount == 3
    assert sept.gross == Decimal("1680") + Decimal(
        "38000"
    )  # Eva's hours + Max's salary (Ida: no shifts)
    assert report.totals[date(2026, 8, 1)].gross == Decimal("840") + Decimal("38000")
    assert report.current_cost == Decimal("39680.00") and report.budget_total == Decimal("40000.00")
    row = report.rows[0]
    assert (
        row["name"] == "Operations"
        and row["over"] is False
        and row["remaining"] == Decimal("320.00")
    )
    assert round(row["ratio"], 3) == 0.992
    # once payroll is computed for the month, the stored payslips win and the row is no longer an estimate
    period = payroll.get_or_create_period(session, date(2026, 9, 1), date(2026, 9, 30))
    payroll.compute_payslips(session, period)
    session.commit()
    report = reports.labour_cost(session, months=1, as_of=AS_OF)
    cell = report.cell(date(2026, 9, 1), company.department.id)
    assert cell is not None and cell.estimated is False and cell.gross == Decimal("39680.00")
    company.department.monthly_budget = Decimal("30000")
    session.commit()
    report = reports.labour_cost(session, months=1, as_of=AS_OF)
    assert report.rows[0]["over"] is True and report.rows[0]["remaining"] < 0
    csv_text = reports.labour_cost_csv(report)
    assert (
        csv_text.startswith("month;department;headcount;")
        and "2026-09-01;Operations;3;" in csv_text
    )


def test_absence_rates(session: Session, company: Company) -> None:
    sick = people.request_time_off(
        session,
        company.eva,
        kind=TimeOffKind.SICK,
        start_date=date(2026, 9, 7),
        end_date=date(2026, 9, 9),
    )  # 3 weekdays
    people.decide_time_off(session, sick, approve=True)
    vacation = people.request_time_off(
        session,
        company.max,
        kind=TimeOffKind.VACATION,
        start_date=date(2026, 9, 28),
        end_date=date(2026, 10, 2),
    )  # spans months: 3 + 2
    people.decide_time_off(session, vacation, approve=True)
    pending = people.request_time_off(
        session,
        company.ida,
        kind=TimeOffKind.SICK,
        start_date=date(2026, 9, 10),
        end_date=date(2026, 9, 10),
    )
    assert pending.status.value == "pending"  # not approved: ignored
    rows = reports.absence(session, months=2, as_of=date(2026, 10, 15))
    sept, october = rows
    assert sept.headcount == 3 and sept.workdays == 22
    assert (
        sept.days_by_kind["sick"] == 3
        and sept.days_by_kind["vacation"] == 3
        and sept.total_days == 6
    )
    assert round(sept.absence_rate, 4) == round(6 / 66, 4) and round(sept.sick_rate, 4) == round(
        3 / 66, 4
    )
    assert october.days_by_kind["vacation"] == 2
    csv_text = reports.absence_csv(rows)
    assert csv_text.splitlines()[1].startswith("2026-09-01;3;22;")


def test_coverage_heatmap(session: Session, company: Company) -> None:
    # templates: Mon-Fri 08-17, 2 people. Staff Monday with one shift 08-12 and one 10-20.
    published(session, company, company.eva, datetime(2026, 9, 7, 8, tzinfo=UTC), 4)
    published(session, company, company.max, datetime(2026, 9, 7, 10, tzinfo=UTC), 10)
    scheduling.create_shift(
        session,
        department=company.department,
        starts_at=datetime(2026, 9, 7, 12, tzinfo=UTC),
        ends_at=datetime(2026, 9, 7, 16, tzinfo=UTC),
    )  # open: not staffed
    session.commit()
    report = reports.coverage(session, days=2, start=MONDAY)
    assert report.days == [MONDAY, MONDAY + timedelta(days=1)]
    assert (
        report.cell(MONDAY, 8).staffed == 1
        and report.cell(MONDAY, 8).required == 2
        and report.cell(MONDAY, 8).gap == 1
    )
    assert report.cell(MONDAY, 11).staffed == 2 and report.cell(MONDAY, 11).gap == 0
    assert report.cell(MONDAY, 18).staffed == 1 and report.cell(MONDAY, 18).required == 0
    assert report.cell(MONDAY, 7).staffed == 0 and report.cell(MONDAY, 23).required == 0
    assert report.max_staffed == 2
    monday = report.day_totals(MONDAY)
    assert monday == {"staffed": 14, "required": 18, "gap": 7}
    tuesday = report.day_totals(MONDAY + timedelta(days=1))
    assert tuesday == {"staffed": 0, "required": 18, "gap": 18}
    assert report.total_gap_hours == 25
    other = people.create_department(session, "Support")
    assert reports.coverage(session, days=1, start=MONDAY, department_id=other.id).cells == {}


def test_digest_text_and_email_action(
    session: Session, company: Company, engine: AutomationEngine, outbox: list[mailer.Message]
) -> None:
    company.department.monthly_budget = Decimal("30000")
    published(session, company, company.eva, datetime(2026, 9, 7, 8, tzinfo=UTC), 8)
    session.commit()
    text = reports.text_digest(session, months=2, as_of=AS_OF)
    assert "Labour cost Sep 2026: 39680.00 SEK" in text and "OVER BUDGET" in text
    assert "Coverage next 7 days" in text and "Absence" in text
    rule = AutomationRule(
        name="digest",
        trigger_type=TriggerType.MANUAL,
        actions=[{"type": "email_report", "params": {"role": "manager", "months": 2}}],
        estimated_minutes_saved=20,
    )
    session.add(rule)
    session.commit()
    run = engine.run_rule_id(rule.id, manual=True)
    assert run.status == RunStatus.SUCCESS and run.minutes_saved == 20
    assert sorted(m.to for m in outbox) == ["admin@nexum.test", "mgr@nexum.test"]
    assert (
        outbox[0].subject.startswith("[My company] Insight digest")
        and "Operations" in outbox[0].body
    )


def test_email_report_without_smtp_is_skipped(
    session: Session, company: Company, engine: AutomationEngine
) -> None:
    rule = AutomationRule(
        name="digest",
        trigger_type=TriggerType.MANUAL,
        actions=[{"type": "email_report", "params": {}}],
    )
    session.add(rule)
    session.commit()
    assert "not configured" in engine.run_rule_id(rule.id, manual=True).log[-1]


def test_chart_helpers() -> None:
    assert charts.slot_color(0) == "#257de0" and charts.slot_color(7) == "#ec4647"
    assert (
        charts.slot_color(8) == charts.OTHER and charts.slot_color(42) == charts.OTHER
    )  # never cycle
    assert (
        charts.sequential_color(0, 5) == charts.SEQUENTIAL[0]
        and charts.sequential_color(5, 5) == charts.SEQUENTIAL[-1]
    )
    assert charts.sequential_color(1, 5) == charts.SEQUENTIAL[2]
    assert (
        charts.nice_ceiling(0) == 1
        and charts.nice_ceiling(7) == 10
        and charts.nice_ceiling(212500) == 250000
    )
    svg = str(
        charts.stacked_bars(
            ["Jul", "Aug"],
            [
                charts.Series("Ops", "#257de0", [100, 150]),
                charts.Series("Support", "#f47230", [50, 0]),
            ],
        )
    )
    assert (
        svg.count("<title>") == 3
        and svg.count("<path") == 2
        and "Aug · Ops: 150" in svg
        and "150" in svg
    )
    assert 'stroke-width="1"' in svg  # hairline grid
    line = str(
        charts.line_chart(
            ["Jul", "Aug", "Sep"],
            [
                charts.Series("Overtime h", "#257de0", [1, 2, 3]),
                charts.Series("Premium h", "#f47230", [3, 3, 3.2]),
            ],
        )
    )
    assert (
        line.count("<circle") == 6
        and 'stroke-width="2"' in line
        and "Overtime h 3" in line
        and "Premium h 3.2" in line
    )
    assert str(charts.legend([charts.Series("A", "#000", [])])) == ""  # one series: no legend
    two = charts.legend([charts.Series("A", "#000", []), charts.Series("B", "#111", [])])
    assert str(two).count("swatch") == 2
    # whole-number data get whole-number ticks; money axes get compact ticks
    days = str(charts.stacked_bars(["Jul"], [charts.Series("Sick", "#000", [1])]))
    assert ">1<" in days and "0.25" not in days and "0.5" not in days
    assert charts.tick_format(250000) == "250\u00a0000" and charts.tick_format(2.5) == "2.5"


def test_reports_api_and_rbac(client: TestClient, session: Session, company: Company) -> None:
    published(session, company, company.eva, datetime(2026, 9, 7, 8, tzinfo=UTC), 8)
    session.commit()
    login(client, "eva@nexum.test")
    assert client.get("/api/v1/reports/labour-cost").status_code == 403
    login(client, "mgr@nexum.test")
    body = client.get("/api/v1/reports/labour-cost", params={"months": 2}).json()
    assert len(body["months"]) == 2 and body["current_month"] == "2026-09-01"
    assert any(c["department"] == "Operations" and c["estimated"] for c in body["cells"])
    assert body["budget_rows"][0]["budget"] is None
    csv_resp = client.get("/api/v1/reports/labour-cost.csv", params={"months": 2})
    assert csv_resp.status_code == 200 and csv_resp.headers["content-type"].startswith("text/csv")
    absence = client.get("/api/v1/reports/absence", params={"months": 1}).json()
    assert absence[0]["headcount"] == 3 and absence[0]["total_days"] == 0
    assert client.get("/api/v1/reports/absence.csv").status_code == 200
    cover = client.get("/api/v1/reports/coverage", params={"days": 2, "start": "2026-09-07"}).json()
    assert cover["days"][0] == "2026-09-07" and cover["day_totals"][0]["staffed"] == 8
    assert client.get("/api/v1/reports/coverage", params={"days": 99}).status_code == 422
    # department budget via API (admin only)
    assert (
        client.patch(
            f"/api/v1/departments/{company.department.id}", json={"monthly_budget": "50000"}
        ).status_code
        == 403
    )
    login(client, "admin@nexum.test")
    r = client.patch(
        f"/api/v1/departments/{company.department.id}",
        json={"monthly_budget": "50000", "cost_center": "OPS-1"},
    )
    assert (
        r.status_code == 200
        and r.json()["monthly_budget"] == "50000.00"
        and r.json()["cost_center"] == "OPS-1"
    )
    assert client.get("/api/v1/reports/labour-cost").json()["budget_total"] == "50000.00"
    r = client.patch(f"/api/v1/departments/{company.department.id}", json={"clear_budget": True})
    assert r.json()["monthly_budget"] is None
    assert (
        client.patch(
            f"/api/v1/departments/{company.department.id}", json={"monthly_budget": "-1"}
        ).status_code
        == 422
    )


def test_reports_page_and_budget_form(
    client: TestClient, session: Session, company: Company
) -> None:
    from tests.test_web import web_login

    published(session, company, company.eva, datetime(2026, 9, 7, 8, tzinfo=UTC), 8)
    sick = people.request_time_off(
        session,
        company.eva,
        kind=TimeOffKind.SICK,
        start_date=date(2026, 9, 8),
        end_date=date(2026, 9, 8),
    )
    people.decide_time_off(session, sick, approve=True)
    session.commit()
    web_login(client, "eva@nexum.test")
    assert client.get("/reports").status_code == 403
    web_login(client, "admin@nexum.test")
    html = client.get("/reports?months=3&days=7").text
    assert "Labour cost by month" in html and "Coverage heatmap" in html and 'class="chart"' in html
    assert "heat-cell" in html and "Table view" in html and "Sick" in html
    assert "set a budget per department below" in html
    assert (
        post(
            client, f"/departments/{company.department.id}/budget", {"monthly_budget": "45 000"}
        ).status_code
        == 303
    )
    html = client.get("/reports").text
    assert "Budget for Operations saved" in html and "of 45" in html
    assert (
        post(
            client, f"/departments/{company.department.id}/budget", {"monthly_budget": ""}
        ).status_code
        == 303
    )
    assert "cleared" in client.get("/reports").text
    assert (
        post(
            client, f"/departments/{company.department.id}/budget", {"monthly_budget": "abc"}
        ).status_code
        == 303
    )
    assert "enter a number" in client.get("/reports").text
    assert "Labour cost this month" in client.get("/dashboard").text
    assert client.get("/reports?months=999").status_code == 200  # clamped
    web_login(client, "mgr@nexum.test")
    assert (
        post(
            client, f"/departments/{company.department.id}/budget", {"monthly_budget": "1"}
        ).status_code
        == 403
    )

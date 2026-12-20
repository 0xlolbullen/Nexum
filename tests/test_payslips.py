"""Payslip PDFs, their delivery by e-mail and the bookkeeping exports."""

import re
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from nexum.automation import AutomationEngine
from nexum.automation.recipes import RECIPES, install_recipes
from nexum.errors import ConflictError, ValidationError
from nexum.models import AutomationRule, RunStatus, TriggerType
from nexum.services import bookkeeping, mailer, payroll, payslips, people
from nexum.services import company as company_service
from nexum.services.pdf import Pdf
from tests.conftest import MONDAY, Company, login, post
from tests.test_payroll import SEPT, publish_week


def closed_period(session: Session, company: Company):
    publish_week(session, company, MONDAY, company.eva, 8, 3)  # 24 h -> 5040
    period = payroll.get_or_create_period(session, *SEPT)
    payroll.close_period(session, period)
    session.commit()
    return period


def pdf_objects_are_addressable(content: bytes) -> bool:
    """Every xref offset must point at the start of its object."""
    xref_at = int(re.search(rb"startxref\n(\d+)\n%%EOF", content).group(1))
    assert content[xref_at:].startswith(b"xref\n")
    entries = re.findall(rb"(\d{10}) 00000 n", content[xref_at:])
    for number, offset in enumerate(entries, start=1):
        if not content[int(offset) :].startswith(f"{number} 0 obj".encode()):
            return False
    return True


def test_pdf_writer_basics() -> None:
    pdf = Pdf()
    pdf.text(48, 64, "Hello (world) \\ å ä ö", size=12, bold=True)
    pdf.text(500, 100, "right", align="right")
    pdf.line(48, 80, 500, 80)
    pdf.rect(48, 90, 100, 10)
    pdf.new_page()
    pdf.text(48, 64, "page two")
    content = pdf.render()
    assert content.startswith(b"%PDF-1.4") and content.rstrip().endswith(b"%%EOF")
    assert content.count(b"/Type /Page\n") == 0 and content.count(b"/Type /Page ") == 2
    assert b"/Count 2" in content and b"/Encoding /WinAnsiEncoding" in content
    assert rb"(Hello \(world\) \\ \345 \344 \366) Tj" in content  # escaped delimiters, cp1252 octal
    assert pdf_objects_are_addressable(content)
    assert pdf.text_width("iii") < pdf.text_width("WWW")
    assert pdf.text_width("abc", bold=True) > pdf.text_width("abc")


def test_payslip_pdf_contents(session: Session, company: Company) -> None:
    company_service.update_company(session, name="Åhléns Ö AB", org_number="556677-8899")
    period = closed_period(session, company)
    settings = company_service.get_company(session)
    eva = next(s for s in period.payslips if s.employee_id == company.eva.id)
    content = payslips.payslip_pdf(eva, settings)
    assert content.startswith(b"%PDF-1.4") and pdf_objects_are_addressable(content)
    assert b"(Eva Lund)" in content and b"(Regular pay)" in content and b"(Gross pay)" in content
    assert b"(5 040.00 SEK)" in content and b"(Org. no 556677-8899)" in content
    assert "Åhléns Ö AB".encode("cp1252") not in content  # non-ASCII is octal-escaped
    assert rb"(\305hl\351ns \326 AB)" in content
    assert payslips.payslip_filename(eva) == "payslip-2026-09-01-eva-lund.pdf"
    everything = payslips.period_pdf(period, settings)
    assert everything.count(b"/Type /Page ") == 3 and b"(Max Berg)" in everything
    assert b"(Ida Aro)" in everything  # zero-hour payslip still gets a page
    empty = payroll.get_or_create_period(session, *SEPT)  # same period, already has slips
    assert empty is period
    assert b"(No payslips" in payslips.period_pdf(
        payroll.get_or_create_period(
            session, MONDAY.replace(month=10, day=1), MONDAY.replace(month=10, day=31)
        ),
        settings,
    )


def test_email_payslips_is_idempotent(
    session: Session, company: Company, outbox: list[mailer.Message]
) -> None:
    period = closed_period(session, company)
    settings = company_service.get_company(session)
    result = payslips.email_payslips(session, period, settings, actor=company.admin)
    assert (result.sent, result.skipped, result.failed) == (3, 0, 0)
    assert result.summary == "sent 3 payslip(s) by e-mail"
    assert sorted(m.to for m in outbox) == ["eva@nexum.test", "ida@nexum.test", "max@nexum.test"]
    message = next(m for m in outbox if m.to == "eva@nexum.test")
    assert message.subject.startswith("Payslip 2026") and message.subject.endswith("My company")
    assert "Gross pay: 5 040.00 SEK" in message.body and "Hi Eva" in message.body
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.filename == "payslip-2026-09-01-eva-lund.pdf"
    assert attachment.mime_type == "application/pdf" and attachment.content.startswith(b"%PDF")
    assert all(slip.emailed_at is not None for slip in period.payslips)
    again = payslips.email_payslips(session, period, settings)
    assert (again.sent, again.skipped) == (0, 3) and len(outbox) == 3
    assert "3 already sent" in again.summary
    resend = payslips.email_payslips(session, period, settings, resend=True)
    assert resend.sent == 3 and len(outbox) == 6


def test_email_payslips_guards(session: Session, company: Company) -> None:
    publish_week(session, company, MONDAY, company.eva, 8, 1)
    period = payroll.get_or_create_period(session, *SEPT)
    payroll.compute_payslips(session, period)
    settings = company_service.get_company(session)
    with pytest.raises(ConflictError):
        payslips.email_payslips(session, period, settings)  # still open
    payroll.close_period(session, period)
    with pytest.raises(ValidationError):
        payslips.email_payslips(session, period, settings)  # no SMTP


def test_email_payslips_counts_transport_failures(
    session: Session, company: Company, outbox: list[mailer.Message]
) -> None:
    period = closed_period(session, company)

    def flaky(_settings, message: mailer.Message) -> None:
        if message.to == "max@nexum.test":
            raise OSError("smtp down")
        outbox.append(message)

    mailer.set_transport(flaky)
    result = payslips.email_payslips(session, period, company_service.get_company(session))
    assert (result.sent, result.failed) == (2, 1) and "1 failed" in result.summary
    max_slip = next(s for s in period.payslips if s.employee_id == company.max.id)
    assert max_slip.emailed_at is None  # retried next time


def test_email_payslips_action_and_recipe(
    session: Session, company: Company, engine: AutomationEngine, outbox: list[mailer.Message]
) -> None:
    rule = AutomationRule(
        name="payslips",
        trigger_type=TriggerType.MANUAL,
        actions=[{"type": "email_payslips", "params": {}}],
        estimated_minutes_saved=30,
    )
    session.add(rule)
    session.commit()
    run = engine.run_rule_id(rule.id, manual=True)
    assert run.status == RunStatus.SUCCESS and "no closed pay period" in run.log[-1]
    assert run.minutes_saved == 0
    period = closed_period(session, company)
    run = engine.run_rule_id(rule.id, manual=True)
    assert run.status == RunStatus.SUCCESS and run.minutes_saved == 30
    assert f"{period.label}: sent 3 payslip(s)" in run.log[-1] and len(outbox) == 3
    # the recipe is installed disabled and listens to pay_period.closed
    install_recipes(session)
    session.commit()
    recipe = next(r for r in RECIPES if r["key"] == "payslip-emails")
    assert recipe["enabled"] is False and recipe["trigger_config"]["event"] == "pay_period.closed"
    installed = session.scalar(
        __import__("sqlalchemy")
        .select(AutomationRule)
        .where(AutomationRule.key == "payslip-emails")
    )
    assert installed is not None and installed.enabled is False


def test_email_payslips_action_without_smtp_is_skipped(
    session: Session, company: Company, engine: AutomationEngine
) -> None:
    closed_period(session, company)
    rule = AutomationRule(
        name="payslips", trigger_type=TriggerType.MANUAL, actions=[{"type": "email_payslips"}]
    )
    session.add(rule)
    session.commit()
    run = engine.run_rule_id(rule.id, manual=True)
    assert run.status == RunStatus.SUCCESS and "not configured" in run.log[-1]


def test_journal_and_sie4(session: Session, company: Company) -> None:
    people.update_department(session, company.department, cost_center="OPS")
    support = people.create_department(session, "Support", "SUP")
    company.max.department_id = support.id
    session.flush()
    company_service.update_company(
        session, org_number="556677-8899", employer_contribution_rate="31.42"
    )
    period = closed_period(session, company)
    settings = company_service.get_company(session)
    entry = bookkeeping.journal(period, settings)
    by_account = {(line.account, line.cost_centre): line.amount for line in entry.lines}
    assert by_account[("7010", "OPS")] == Decimal("5040.00")  # Eva, hourly (Ida earned nothing)
    assert by_account[("7210", "SUP")] == Decimal("38000.00")  # Max, salaried
    assert by_account[("2910", None)] == Decimal("-43040.00")
    assert by_account[("7510", "OPS")] == Decimal("1583.57")  # 5040 * 31.42 %
    assert by_account[("7510", "SUP")] == Decimal("11939.60")
    assert by_account[("2731", None)] == Decimal("-13523.17")
    assert entry.balanced and entry.total_debit == Decimal("56563.17")
    assert entry.cost_centres == {"OPS": "Operations", "SUP": "Support"}
    text = bookkeeping.sie4(period, settings).decode("cp437")
    lines = text.split("\r\n")
    assert lines[0] == "#FLAGGA 0" and "#SIETYP 4" in lines and '#FNAMN "My company"' in lines
    assert "#ORGNR 556677-8899" in lines and "#RAR 0 20260101 20261231" in lines
    assert '#KONTO 7010 "Löner till kollektivanställda"' in lines  # Swedish letters survive PC8
    assert '#DIM 1 "Kostnadsställe"' in lines and '#OBJEKT 1 "OPS" "Operations"' in lines
    assert any(line.startswith('#VER "L" "" 20260930 "Payroll ') for line in lines)
    trans = [line for line in lines if line.strip().startswith("#TRANS")]
    assert '   #TRANS 7010 {1 "OPS"} 5040.00 "" "Payroll 2026-09-01' in text
    assert "#TRANS 2910 {} -43040.00" in text
    amounts = [re.search(r"\} (-?\d+\.\d+) ", line).group(1) for line in trans]
    assert sum(Decimal(a) for a in amounts) == 0
    csv_text = bookkeeping.journal_csv(entry)
    assert csv_text.startswith("date;account;account_name;cost_centre;debit;credit;text\n")
    assert "2026-09-30;7010;Löner till kollektivanställda;OPS;5040.00;0.00;" in csv_text


def test_journal_requires_closed_period(session: Session, company: Company) -> None:
    period = payroll.get_or_create_period(session, *SEPT)
    with pytest.raises(ConflictError):
        bookkeeping.journal(period, company_service.get_company(session))


def test_account_settings_validation(session: Session) -> None:
    assert bookkeeping.validate_accounts(None) == bookkeeping.DEFAULT_ACCOUNTS
    custom = bookkeeping.validate_accounts({"wages_hourly": "7011", "accrued_wages": ""})
    assert custom["wages_hourly"] == "7011" and custom["accrued_wages"] == "2910"
    with pytest.raises(ValidationError):
        bookkeeping.validate_accounts({"wages_hourly": "70x1"})
    with pytest.raises(ValidationError):
        bookkeeping.validate_accounts({"nope": "7011"})
    with pytest.raises(ValidationError):
        company_service.update_company(session, employer_contribution_rate="140")
    row = company_service.update_company(
        session, bookkeeping_accounts={"wages_salaried": "7220"}, employer_contribution_rate="10.21"
    )
    assert bookkeeping.accounts_for(row)["wages_salaried"] == "7220"
    assert row.employer_contribution_rate == Decimal("10.21")


def test_payroll_api_documents(
    client: TestClient, session: Session, company: Company, outbox: list[mailer.Message]
) -> None:
    period = closed_period(session, company)
    eva = next(s for s in period.payslips if s.employee_id == company.eva.id)
    max_slip = next(s for s in period.payslips if s.employee_id == company.max.id)
    login(client, "eva@nexum.test")
    assert (
        client.get(f"/api/v1/payroll/periods/{period.id}/payslips/{eva.id}.pdf").status_code == 403
    )
    mine = client.get(f"/api/v1/payroll/me/payslips/{eva.id}.pdf")
    assert mine.status_code == 200 and mine.headers["content-type"] == "application/pdf"
    assert (
        mine.content.startswith(b"%PDF") and "eva-lund.pdf" in mine.headers["content-disposition"]
    )
    assert client.get(f"/api/v1/payroll/me/payslips/{max_slip.id}.pdf").status_code == 404
    assert client.post(f"/api/v1/payroll/periods/{period.id}/email").status_code == 403
    login(client, "mgr@nexum.test")
    assert (
        client.get(f"/api/v1/payroll/periods/{period.id}/payslips/{eva.id}.pdf").status_code == 200
    )
    assert (
        client.get(f"/api/v1/payroll/periods/{period.id}/payslips.pdf").content.count(
            b"/Type /Page "
        )
        == 3
    )
    sie = client.get(f"/api/v1/payroll/periods/{period.id}/export.se")
    assert sie.status_code == 200 and sie.content.decode("cp437").startswith("#FLAGGA 0")
    assert sie.headers["content-disposition"].endswith('.se"')
    journal = client.get(f"/api/v1/payroll/periods/{period.id}/journal").json()
    assert journal["balanced"] is True and journal["lines"][0]["account"] == "7010"
    assert journal["total_debit"] == "56563.17"
    assert client.post(f"/api/v1/payroll/periods/{period.id}/email").status_code == 403
    login(client, "admin@nexum.test")
    assert client.post(f"/api/v1/payroll/periods/{period.id}/email").json() == {
        "sent": 3,
        "skipped": 0,
        "failed": 0,
    }
    assert client.post(f"/api/v1/payroll/periods/{period.id}/email").json()["skipped"] == 3
    assert (
        client.post(f"/api/v1/payroll/periods/{period.id}/email", params={"resend": "true"}).json()[
            "sent"
        ]
        == 3
    )
    # open periods cannot be exported to bookkeeping
    open_period = client.post(
        "/api/v1/payroll/periods", json={"start_date": "2026-10-01", "end_date": "2026-10-31"}
    ).json()
    assert client.get(f"/api/v1/payroll/periods/{open_period['id']}/export.se").status_code == 409
    # company settings carry the bookkeeping fields
    body = client.get("/api/v1/company").json()
    assert (
        body["bookkeeping_accounts"]["wages_hourly"] == "7010"
        and body["employer_contribution_rate"] == "31.42"
    )
    r = client.patch(
        "/api/v1/company",
        json={"org_number": "556677-8899", "bookkeeping_accounts": {"wages_hourly": "7012"}},
    )
    assert r.status_code == 200 and r.json()["org_number"] == "556677-8899"
    assert r.json()["bookkeeping_accounts"]["wages_hourly"] == "7012"
    assert r.json()["bookkeeping_accounts"]["accrued_wages"] == "2910"
    assert (
        client.patch(
            "/api/v1/company", json={"bookkeeping_accounts": {"wages_hourly": "abc"}}
        ).status_code
        == 422
    )


def test_payroll_web_documents(
    client: TestClient, session: Session, company: Company, outbox: list[mailer.Message]
) -> None:
    from tests.test_web import web_login

    period = closed_period(session, company)
    eva = next(s for s in period.payslips if s.employee_id == company.eva.id)
    web_login(client, "admin@nexum.test")
    html = client.get(f"/payroll/{period.id}").text
    assert "E-mail payslips" in html and "Bookkeeping" in html and f"/payslips/{eva.id}.pdf" in html
    assert (
        client.get(f"/payroll/{period.id}/payslips/{eva.id}.pdf").headers["content-type"]
        == "application/pdf"
    )
    assert client.get(f"/payroll/{period.id}/payslips.pdf").content.startswith(b"%PDF")
    assert (
        client.get(f"/payroll/{period.id}/payslips/{eva.id}").status_code == 200
    )  # HTML twin still works
    assert "Download PDF" in client.get(f"/payroll/{period.id}/payslips/{eva.id}").text
    journal_html = client.get(f"/payroll/{period.id}/journal").text
    assert (
        "balanced" in journal_html and "7010" in journal_html and "Download SIE 4" in journal_html
    )
    assert (
        client.get(f"/payroll/{period.id}/export.se").content.decode("cp437").startswith("#FLAGGA")
    )
    assert client.get(f"/payroll/{period.id}/journal.csv").text.startswith("date;account")
    assert post(client, f"/payroll/{period.id}/email").status_code == 303
    html = client.get(f"/payroll/{period.id}").text
    assert "Sent 3 payslip(s) by e-mail" in html and "e-mailed" in html and len(outbox) == 3
    # settings form round-trips the bookkeeping fields
    settings_html = client.get("/settings").text
    assert 'name="account_wages_hourly"' in settings_html and "Organisation number" in settings_html
    form = {
        "name": "My company",
        "timezone": "UTC",
        "currency": "SEK",
        "org_number": "556677-8899",
        "employer_contribution_rate": "31.42",
        "account_wages_hourly": "7011",
    }
    assert post(client, "/settings", form).status_code == 303
    row = company_service.get_company(session)
    session.refresh(row)
    assert (
        row.org_number == "556677-8899" and bookkeeping.accounts_for(row)["wages_hourly"] == "7011"
    )
    # the employee downloads their own PDF, nobody else's
    web_login(client, "eva@nexum.test")
    assert "PDF" in client.get("/me/pay").text
    assert client.get(f"/me/pay/{eva.id}.pdf").headers["content-type"] == "application/pdf"
    other = next(s for s in period.payslips if s.employee_id == company.max.id)
    assert client.get(f"/me/pay/{other.id}.pdf").status_code == 404
    assert client.get(f"/payroll/{period.id}/export.se").status_code == 403
    # an open period shows neither the e-mail button nor the journal
    web_login(client, "admin@nexum.test")
    open_id = payroll.get_or_create_period(
        session, MONDAY.replace(month=10, day=1), MONDAY.replace(month=10, day=31)
    ).id
    session.commit()
    assert "Close the period first" in client.get(f"/payroll/{open_id}/journal").text
    assert client.get(f"/payroll/{open_id}/export.se").status_code == 409

"""Payslip documents and their delivery by e-mail.

The PDF mirrors the printable payslip page. Delivery is idempotent: each payslip records
when it was e-mailed, so a re-run only sends what is still missing (unless ``resend``).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from nexum import __version__
from nexum.errors import ConflictError, ValidationError
from nexum.models import CompanySettings, PayPeriod, PayPeriodStatus, Payslip, User
from nexum.models.types import utcnow
from nexum.services import audit, mailer
from nexum.services.calendar import to_local
from nexum.services.pdf import Pdf

log = logging.getLogger("nexum.payslips")

MARGIN = 48.0
PDF_MIME = "application/pdf"


def _money(value: Decimal | str | int | float, currency: str | None = None) -> str:
    text = f"{Decimal(str(value)):,.2f}".replace(",", " ")
    return f"{text} {currency}" if currency else text


def payslip_filename(slip: Payslip) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", slip.employee.full_name.lower()).strip("-")
    return f"payslip-{slip.pay_period.start_date.isoformat()}-{name}.pdf"


def _draw_payslip(pdf: Pdf, slip: Payslip, settings: CompanySettings) -> None:
    period, employee, currency = slip.pay_period, slip.employee, slip.currency
    details: dict[str, Any] = slip.details or {}
    right = pdf.width - MARGIN
    y = 64.0
    pdf.text(MARGIN, y, settings.name, size=16, bold=True)
    pdf.text(right, y, "PAYSLIP", size=12, bold=True, align="right", gray=0.4)
    y += 16
    if settings.org_number:
        pdf.text(MARGIN, y, f"Org. no {settings.org_number}", size=9, gray=0.4)
    pdf.text(
        right,
        y,
        f"Period {period.label} · {period.status.value}",
        size=9,
        align="right",
        gray=0.4,
    )
    y += 10
    pdf.line(MARGIN, y, right, y, gray=0.75)
    y += 26
    pdf.text(MARGIN, y, employee.full_name, size=12, bold=True)
    generated = to_local(slip.generated_at).strftime("%Y-%m-%d %H:%M")
    pdf.text(right, y, f"Generated {generated}", size=9, align="right", gray=0.4)
    y += 14
    pdf.text(MARGIN, y, employee.email, size=9, gray=0.3)
    y += 12
    department = employee.department.name if employee.department else ""
    role = f"{department} · {employee.title}" if employee.title else department
    if role:
        pdf.text(MARGIN, y, role, size=9, gray=0.3)
        y += 12
    pdf.text(
        MARGIN, y, f"Employee #{employee.id} · {employee.pay_type.value} pay", size=9, gray=0.3
    )
    y += 26

    columns = (MARGIN, MARGIN + 250, MARGIN + 320, right)
    pdf.rect(MARGIN, y - 11, right - MARGIN, 16, gray=0.94)
    for x, label in zip(columns[:3], ("Line", "Hours", "Rate"), strict=True):
        pdf.text(x + 4, y, label, size=8, bold=True, gray=0.3)
    pdf.text(right - 4, y, "Amount", size=8, bold=True, align="right", gray=0.3)

    if details.get("hourly_rate"):
        rate = f"{_money(details['hourly_rate'], currency)}/h"
    elif details.get("monthly_salary"):
        salary = _money(details["monthly_salary"], currency)
        rate = f"{salary}/month \u00d7 {details.get('proration', '1')}"
    else:
        rate = ""
    rows: list[tuple[str, str, str, str]] = [
        ("Regular pay", f"{slip.regular_hours}", rate, _money(slip.base_amount)),
        (
            f"Overtime (\u00d7{details.get('overtime_multiplier', '')})",
            f"{slip.overtime_hours}",
            f"{_money(details['hourly_equivalent'], currency)}/h eq."
            if details.get("hourly_equivalent")
            else "",
            _money(slip.overtime_amount),
        ),
    ]
    premiums: dict[str, Any] = details.get("premiums", {})
    for index, (label, hours) in enumerate(premiums.items()):
        rows.append(
            (
                f"Premium · {label}",
                str(hours),
                "",
                _money(slip.premium_amount) if index == 0 else "",
            )
        )
    if slip.adjustments_amount:
        label = "Adjustments"
        if details.get("unpaid_leave_days"):
            label += f" (unpaid leave {details['unpaid_leave_days']} day(s))"
        rows.append((label, "", "", _money(slip.adjustments_amount)))
    for line, hours, rate_text, amount in rows:
        y += 18
        pdf.text(columns[0] + 4, y, line, size=10)
        pdf.text(columns[1] + 4, y, hours, size=10)
        pdf.text(columns[2] + 4, y, rate_text, size=9, gray=0.3)
        pdf.text(right - 4, y, amount, size=10, align="right")
    y += 10
    pdf.line(MARGIN, y, right, y, gray=0.75)
    y += 18
    pdf.text(MARGIN + 4, y, "Gross pay", size=11, bold=True)
    pdf.text(right - 4, y, _money(slip.gross_amount, currency), size=11, bold=True, align="right")

    weeks: list[dict[str, Any]] = details.get("weeks", [])
    if weeks:
        y += 34
        pdf.text(MARGIN, y, "Week by week", size=10, bold=True)
        y += 8
        week_columns = (MARGIN, MARGIN + 90, MARGIN + 160, MARGIN + 230, MARGIN + 300, MARGIN + 370)
        pdf.rect(MARGIN, y - 1, right - MARGIN, 14, gray=0.94)
        y += 9
        headers = ("Week", "Regular", "Overtime", "Entries", "Shifts", "Premium hours")
        for x, label in zip(week_columns, headers, strict=True):
            pdf.text(x + 4, y, label, size=8, bold=True, gray=0.3)
        for week in weeks:
            y += 14
            premium_text = ", ".join(f"{k} {v}" for k, v in week.get("premium_hours", {}).items())
            values = (
                str(week.get("week_start", "")),
                str(week.get("regular_hours", "")),
                str(week.get("overtime_hours", "")),
                str(week.get("from_time_entries", "")),
                str(week.get("from_shifts", "")),
                premium_text,
            )
            for x, value in zip(week_columns, values, strict=True):
                pdf.text(x + 4, y, value, size=9)

    note = (
        f"Overtime above {details.get('weekly_overtime_threshold_hours', '')} h per week. "
        "Premiums pay the extra share of the multiplier on hours inside evening, night, "
        "weekend or holiday windows."
    )
    pdf.text(MARGIN, pdf.height - 52, note, size=8, gray=0.45)
    pdf.text(MARGIN, pdf.height - 40, f"Generated by Nexum {__version__}.", size=8, gray=0.45)


def payslip_pdf(slip: Payslip, settings: CompanySettings) -> bytes:
    """One A4 page for a single payslip."""
    pdf = Pdf()
    _draw_payslip(pdf, slip, settings)
    return pdf.render()


def period_pdf(period: PayPeriod, settings: CompanySettings) -> bytes:
    """Every payslip of the period, one page each, sorted by employee name."""
    pdf = Pdf()
    slips = sorted(period.payslips, key=lambda p: (p.employee.last_name, p.employee.first_name))
    for index, slip in enumerate(slips):
        if index:
            pdf.new_page()
        _draw_payslip(pdf, slip, settings)
    if not slips:
        pdf.text(MARGIN, 64, f"No payslips in {period.label}.", size=12)
    return pdf.render()


@dataclass
class EmailResult:
    sent: int = 0
    skipped: int = 0
    failed: int = 0

    @property
    def summary(self) -> str:
        parts = [f"sent {self.sent} payslip(s) by e-mail"]
        if self.skipped:
            parts.append(f"{self.skipped} already sent")
        if self.failed:
            parts.append(f"{self.failed} failed")
        return ", ".join(parts)


def send_payslip(
    session: Session,
    slip: Payslip,
    settings: CompanySettings,
    *,
    actor: User | None = None,
    resend: bool = False,
) -> str:
    """E-mail one payslip as a PDF; returns ``sent``, ``skipped`` or ``failed``."""
    if slip.emailed_at is not None and not resend:
        return "skipped"
    employee = slip.employee
    period = slip.pay_period
    body = (
        f"Hi {employee.first_name},\n\n"
        f"Your payslip for {period.label} is attached as a PDF.\n"
        f"Gross pay: {_money(slip.gross_amount, slip.currency)}.\n\n"
        "Sign in to Nexum (My pay) to see the details.\n\n"
        f"{settings.name}\n"
    )
    attachment = mailer.Attachment(
        filename=payslip_filename(slip), content=payslip_pdf(slip, settings), mime_type=PDF_MIME
    )
    try:
        mailer.send(
            settings,
            employee.email,
            f"Payslip {period.label} - {settings.name}",
            body,
            attachments=[attachment],
        )
    except Exception:
        log.exception("could not e-mail payslip %s to %s", slip.id, employee.email)
        return "failed"
    slip.emailed_at = utcnow()
    audit.record(session, "payslip.emailed", "payslip", slip.id, actor=actor, to=employee.email)
    return "sent"


def email_payslips(
    session: Session,
    period: PayPeriod,
    settings: CompanySettings,
    *,
    actor: User | None = None,
    resend: bool = False,
) -> EmailResult:
    """E-mail every payslip of a closed or paid period to its employee."""
    if period.status == PayPeriodStatus.OPEN:
        raise ConflictError("Close the pay period before e-mailing payslips")
    if not settings.email_configured:
        raise ValidationError("E-mail is not configured (Settings → E-mail delivery)")
    result = EmailResult()
    for slip in sorted(period.payslips, key=lambda p: p.id):
        outcome = send_payslip(session, slip, settings, actor=actor, resend=resend)
        setattr(result, outcome, getattr(result, outcome) + 1)
    session.flush()
    return result

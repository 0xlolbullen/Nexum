"""Bookkeeping exports: the payroll journal of a pay period and its SIE 4 file.

The journal books gross wages per account and cost centre, the matching accrued wage
liability, and statutory employer contributions at the company's rate. Account numbers
follow the Swedish BAS chart by default and can be changed in company settings.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from nexum import __version__
from nexum.errors import ConflictError, ValidationError
from nexum.models import CompanySettings, PayPeriod, PayPeriodStatus, PayType
from nexum.models.types import utcnow

DEFAULT_ACCOUNTS: dict[str, str] = {
    "wages_hourly": "7010",
    "wages_salaried": "7210",
    "accrued_wages": "2910",
    "employer_contributions": "7510",
    "employer_contributions_liability": "2731",
}
ACCOUNT_LABELS: dict[str, str] = {
    "wages_hourly": "Wages, hourly employees",
    "wages_salaried": "Salaries, monthly employees",
    "accrued_wages": "Accrued wages (liability)",
    "employer_contributions": "Employer contributions (cost)",
    "employer_contributions_liability": "Employer contributions (liability)",
}
ACCOUNT_NAMES: dict[str, str] = {
    "7010": "Löner till kollektivanställda",
    "7210": "Löner till tjänstemän",
    "2910": "Upplupna löner",
    "7510": "Lagstadgade sociala avgifter",
    "2731": "Avräkning lagstadgade sociala avgifter",
}
COST_CENTRE_DIMENSION = 1
CENT = Decimal("0.01")


def _money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def accounts_for(settings: CompanySettings) -> dict[str, str]:
    """The effective account numbers: defaults overlaid with the company's choices."""
    stored = settings.bookkeeping_accounts or {}
    return {key: str(stored.get(key) or default) for key, default in DEFAULT_ACCOUNTS.items()}


def validate_accounts(value: Any) -> dict[str, str]:
    """Accept a mapping of account keys to 3-6 digit account numbers; fill in defaults."""
    if value is None:
        return dict(DEFAULT_ACCOUNTS)
    if not isinstance(value, dict):
        raise ValidationError("bookkeeping_accounts must be an object")
    unknown = set(value) - set(DEFAULT_ACCOUNTS)
    if unknown:
        raise ValidationError(f"Unknown bookkeeping accounts: {', '.join(sorted(unknown))}")
    result = dict(DEFAULT_ACCOUNTS)
    for key, raw in value.items():
        number = str(raw).strip()
        if not number:
            continue
        if not number.isdigit() or not 3 <= len(number) <= 6:
            raise ValidationError(f"{ACCOUNT_LABELS[key]}: '{raw}' is not an account number")
        result[key] = number
    return result


@dataclass(frozen=True)
class JournalLine:
    account: str
    name: str
    cost_centre: str | None
    amount: Decimal  # debit positive, credit negative
    text: str

    @property
    def debit(self) -> Decimal:
        return self.amount if self.amount > 0 else Decimal("0.00")

    @property
    def credit(self) -> Decimal:
        return -self.amount if self.amount < 0 else Decimal("0.00")


@dataclass(frozen=True)
class Journal:
    period: PayPeriod
    booked_on: date
    text: str
    lines: list[JournalLine]
    cost_centres: dict[str, str]  # code -> department name

    @property
    def total_debit(self) -> Decimal:
        return sum((line.debit for line in self.lines), Decimal("0.00"))

    @property
    def total_credit(self) -> Decimal:
        return sum((line.credit for line in self.lines), Decimal("0.00"))

    @property
    def balanced(self) -> bool:
        return self.total_debit == self.total_credit


def _account_name(number: str, key: str) -> str:
    return ACCOUNT_NAMES.get(number, ACCOUNT_LABELS[key])


def journal(period: PayPeriod, settings: CompanySettings) -> Journal:
    """Aggregate the period's payslips into balanced journal lines."""
    if period.status == PayPeriodStatus.OPEN:
        raise ConflictError("Close the pay period before exporting it to bookkeeping")
    accounts = accounts_for(settings)
    rate = (settings.employer_contribution_rate or Decimal("0")) / Decimal("100")
    wages: dict[tuple[str, str | None], Decimal] = {}
    contributions: dict[str | None, Decimal] = {}
    cost_centres: dict[str, str] = {}
    for slip in period.payslips:
        if not slip.gross_amount:
            continue
        department = slip.employee.department
        centre = department.cost_center if department and department.cost_center else None
        if centre and department is not None:
            cost_centres[centre] = department.name
        key = "wages_hourly" if slip.employee.pay_type == PayType.HOURLY else "wages_salaried"
        wages[(key, centre)] = wages.get((key, centre), Decimal("0")) + slip.gross_amount
        contributions[centre] = contributions.get(centre, Decimal("0")) + slip.gross_amount
    text = f"Payroll {period.label}"
    lines: list[JournalLine] = []
    for (key, centre), amount in sorted(
        wages.items(), key=lambda item: (item[0][0], item[0][1] or "")
    ):
        number = accounts[key]
        lines.append(JournalLine(number, _account_name(number, key), centre, _money(amount), text))
    gross_total = _money(sum(wages.values(), Decimal("0")))
    if gross_total:
        number = accounts["accrued_wages"]
        lines.append(
            JournalLine(number, _account_name(number, "accrued_wages"), None, -gross_total, text)
        )
    contribution_total = Decimal("0")
    for centre, gross in sorted(contributions.items(), key=lambda item: item[0] or ""):
        amount = _money(gross * rate)
        if not amount:
            continue
        contribution_total += amount
        number = accounts["employer_contributions"]
        lines.append(
            JournalLine(
                number,
                _account_name(number, "employer_contributions"),
                centre,
                amount,
                f"Employer contributions {period.label}",
            )
        )
    if contribution_total:
        number = accounts["employer_contributions_liability"]
        lines.append(
            JournalLine(
                number,
                _account_name(number, "employer_contributions_liability"),
                None,
                -contribution_total,
                f"Employer contributions {period.label}",
            )
        )
    return Journal(period, period.end_date, text, lines, cost_centres)


def _sie_text(value: str) -> str:
    return '"' + value.replace('"', "'") + '"'


def sie4(period: PayPeriod, settings: CompanySettings) -> bytes:
    """The journal as a SIE 4 file (PC8 / code page 437, CRLF line endings)."""
    entry = journal(period, settings)
    year_start = date(entry.booked_on.year, 1, 1)
    year_end = date(entry.booked_on.year, 12, 31)
    rows = [
        "#FLAGGA 0",
        f"#PROGRAM {_sie_text('Nexum')} {_sie_text(__version__)}",
        "#FORMAT PC8",
        f"#GEN {utcnow():%Y%m%d}",
        "#SIETYP 4",
        f"#FNAMN {_sie_text(settings.name)}",
    ]
    if settings.org_number:
        rows.append(f"#ORGNR {settings.org_number}")
    rows += [
        f"#VALUTA {settings.currency}",
        f"#RAR 0 {year_start:%Y%m%d} {year_end:%Y%m%d}",
    ]
    for number, name in sorted({(line.account, line.name) for line in entry.lines}):
        rows.append(f"#KONTO {number} {_sie_text(name)}")
    if entry.cost_centres:
        rows.append(f"#DIM {COST_CENTRE_DIMENSION} {_sie_text('Kostnadsställe')}")
        for code, name in sorted(entry.cost_centres.items()):
            rows.append(f"#OBJEKT {COST_CENTRE_DIMENSION} {_sie_text(code)} {_sie_text(name)}")
    rows.append(
        f"#VER {_sie_text('L')} {_sie_text('')} {entry.booked_on:%Y%m%d} {_sie_text(entry.text)}"
    )
    rows.append("{")
    for line in entry.lines:
        objects = (
            f"{{{COST_CENTRE_DIMENSION} {_sie_text(line.cost_centre)}}}"
            if line.cost_centre
            else "{}"
        )
        amount = f"{line.amount:.2f}"
        rows.append(
            f"   #TRANS {line.account} {objects} {amount} {_sie_text('')} {_sie_text(line.text)}"
        )
    rows.append("}")
    return ("\r\n".join(rows) + "\r\n").encode("cp437", "replace")


def journal_csv(entry: Journal) -> str:
    """The same lines as CSV for systems without a SIE importer."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(["date", "account", "account_name", "cost_centre", "debit", "credit", "text"])
    for line in entry.lines:
        writer.writerow(
            [
                entry.booked_on.isoformat(),
                line.account,
                line.name,
                line.cost_centre or "",
                f"{line.debit:.2f}",
                f"{line.credit:.2f}",
                line.text,
            ]
        )
    return buffer.getvalue()

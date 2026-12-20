"""Insight reports: labour cost vs budget, overtime and premium trends, absence, coverage.

Everything here is derived from data the other services already maintain. Months are
calendar months in the company time zone; payslips are used when a monthly period has
been computed, otherwise the cost is estimated live with the payroll rules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexum.models import (
    Department,
    Employee,
    PayPeriod,
    ScheduleTemplate,
    ShiftStatus,
    TimeOffKind,
    TimeOffRequest,
    TimeOffStatus,
)
from nexum.services import payroll, people, scheduling
from nexum.services.calendar import (
    day_window,
    days_between,
    get_timezone,
    iter_days,
    local_datetime,
    month_bounds,
    today,
)
from nexum.services.company import payroll_rules

ZERO = Decimal("0")
UNASSIGNED = "Unassigned"


def month_starts(as_of: date, months: int) -> list[date]:
    """First days of the ``months`` calendar months ending with ``as_of``'s month."""
    first = as_of.replace(day=1)
    out: list[date] = []
    for _ in range(max(months, 1)):
        out.append(first)
        first = (first - timedelta(days=1)).replace(day=1)
    return list(reversed(out))


def month_label(first: date) -> str:
    return first.strftime("%b %Y")


# --- labour cost -----------------------------------------------------------------------------


@dataclass
class CostCell:
    month: date
    department_id: int | None
    department: str
    gross: Decimal = ZERO
    overtime_amount: Decimal = ZERO
    premium_amount: Decimal = ZERO
    regular_hours: Decimal = ZERO
    overtime_hours: Decimal = ZERO
    premium_hours: Decimal = ZERO
    headcount: int = 0
    estimated: bool = False


@dataclass
class LabourCostReport:
    months: list[date]
    departments: list[dict[str, Any]]  # id, name, budget
    cells: dict[tuple[date, int | None], CostCell]
    totals: dict[date, CostCell]
    current_month: date
    budget_total: Decimal
    current_cost: Decimal
    rows: list[dict[str, Any]] = field(default_factory=list)  # cost vs budget per department

    def cell(self, month: date, department_id: int | None) -> CostCell | None:
        return self.cells.get((month, department_id))


def _employee_active_in(employee: Employee, first: date, last: date) -> bool:
    return employee.start_date <= last and (employee.end_date is None or employee.end_date >= first)


def labour_cost(session: Session, months: int = 6, as_of: date | None = None) -> LabourCostReport:
    as_of = as_of or today()
    rules = payroll_rules(session)
    starts = month_starts(as_of, months)
    departments = list(session.scalars(select(Department).order_by(Department.id)))
    dept_names = {d.id: d.name for d in departments}
    employees = people.list_employees(session, active_only=False)
    cells: dict[tuple[date, int | None], CostCell] = {}
    totals: dict[date, CostCell] = {}

    def bucket(month: date, department_id: int | None) -> CostCell:
        key = (month, department_id)
        if key not in cells:
            name = dept_names.get(department_id, UNASSIGNED) if department_id else UNASSIGNED
            cells[key] = CostCell(month, department_id, name)
        return cells[key]

    for first in starts:
        last = month_bounds(first)[1]
        total = CostCell(first, None, "Total")
        totals[first] = total
        stored = session.scalar(
            select(PayPeriod).where(PayPeriod.start_date == first, PayPeriod.end_date == last)
        )
        use_stored = stored is not None and bool(stored.payslips)
        period = stored or PayPeriod(start_date=first, end_date=last, currency=rules.currency)
        slips_by_employee = (
            {slip.employee_id: slip for slip in stored.payslips} if use_stored and stored else {}
        )
        for employee in employees:
            if not _employee_active_in(employee, first, last):
                continue
            if use_stored and employee.id in slips_by_employee:
                slip = slips_by_employee[employee.id]
                gross, ot_amt, pr_amt = slip.gross_amount, slip.overtime_amount, slip.premium_amount
                reg_h, ot_h, pr_h = slip.regular_hours, slip.overtime_hours, slip.premium_hours
                estimated = False
            else:
                calc = payroll.calculate_payslip(session, employee, period, rules)
                gross, ot_amt, pr_amt = calc.gross_amount, calc.overtime_amount, calc.premium_amount
                reg_h, ot_h, pr_h = calc.regular_hours, calc.overtime_hours, calc.premium_hours
                estimated = True
            for cell in (bucket(first, employee.department_id), total):
                cell.gross += gross
                cell.overtime_amount += ot_amt
                cell.premium_amount += pr_amt
                cell.regular_hours += reg_h
                cell.overtime_hours += ot_h
                cell.premium_hours += pr_h
                cell.headcount += 1
                cell.estimated = cell.estimated or estimated

    current = starts[-1]
    rows: list[dict[str, Any]] = []
    budget_total = ZERO
    for dept in departments:
        cost = cells.get((current, dept.id))
        gross = cost.gross if cost else ZERO
        budget = dept.monthly_budget
        if budget is not None:
            budget_total += budget
        ratio = float(gross / budget) if budget else None
        rows.append(
            {
                "department_id": dept.id,
                "name": dept.name,
                "cost": payroll.money(gross),
                "budget": budget,
                "ratio": ratio,
                "over": budget is not None and gross > budget,
                "remaining": payroll.money(budget - gross) if budget is not None else None,
                "estimated": cost.estimated if cost else False,
            }
        )
    if (current, None) in cells:
        cell = cells[(current, None)]
        rows.append(
            {
                "department_id": None,
                "name": UNASSIGNED,
                "cost": payroll.money(cell.gross),
                "budget": None,
                "ratio": None,
                "over": False,
                "remaining": None,
                "estimated": cell.estimated,
            }
        )
    return LabourCostReport(
        months=starts,
        departments=[{"id": d.id, "name": d.name, "budget": d.monthly_budget} for d in departments],
        cells=cells,
        totals=totals,
        current_month=current,
        budget_total=payroll.money(budget_total),
        current_cost=payroll.money(totals[current].gross),
        rows=rows,
    )


def labour_cost_csv(report: LabourCostReport) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    writer.writerow(
        [
            "month",
            "department",
            "headcount",
            "regular_hours",
            "overtime_hours",
            "premium_hours",
            "gross",
            "overtime_amount",
            "premium_amount",
            "budget",
            "estimated",
        ]
    )
    budgets = {d["id"]: d["budget"] for d in report.departments}
    for (month, department_id), cell in sorted(
        report.cells.items(), key=lambda kv: (kv[0][0], kv[1].department)
    ):
        writer.writerow(
            [
                month.isoformat(),
                cell.department,
                cell.headcount,
                cell.regular_hours,
                cell.overtime_hours,
                cell.premium_hours,
                payroll.money(cell.gross),
                payroll.money(cell.overtime_amount),
                payroll.money(cell.premium_amount),
                budgets.get(department_id) if department_id is not None else "",
                "yes" if cell.estimated else "no",
            ]
        )
    return buffer.getvalue()


# --- absence ----------------------------------------------------------------------------------


@dataclass
class AbsenceMonth:
    month: date
    headcount: int
    workdays: int
    days_by_kind: dict[str, int]
    total_days: int
    absence_rate: float  # share of available workdays lost to any approved leave
    sick_rate: float


def absence(session: Session, months: int = 6, as_of: date | None = None) -> list[AbsenceMonth]:
    as_of = as_of or today()
    starts = month_starts(as_of, months)
    employees = people.list_employees(session, active_only=False)
    requests = list(
        session.scalars(
            select(TimeOffRequest).where(
                TimeOffRequest.status == TimeOffStatus.APPROVED,
                TimeOffRequest.end_date >= starts[0],
                TimeOffRequest.start_date <= month_bounds(starts[-1])[1],
            )
        )
    )
    out: list[AbsenceMonth] = []
    for first in starts:
        last = month_bounds(first)[1]
        headcount = sum(1 for e in employees if _employee_active_in(e, first, last))
        workdays = sum(1 for d in iter_days(first, last) if d.weekday() < 5)
        by_kind: dict[str, int] = {kind.value: 0 for kind in TimeOffKind}
        for request in requests:
            lo, hi = max(request.start_date, first), min(request.end_date, last)
            if hi < lo:
                continue
            by_kind[request.kind.value] += sum(1 for d in iter_days(lo, hi) if d.weekday() < 5)
        total = sum(by_kind.values())
        available = headcount * workdays
        out.append(
            AbsenceMonth(
                month=first,
                headcount=headcount,
                workdays=workdays,
                days_by_kind=by_kind,
                total_days=total,
                absence_rate=(total / available) if available else 0.0,
                sick_rate=(by_kind[TimeOffKind.SICK.value] / available) if available else 0.0,
            )
        )
    return out


def absence_csv(rows: list[AbsenceMonth]) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    kinds = [k.value for k in TimeOffKind]
    writer.writerow(
        ["month", "headcount", "workdays", *kinds, "total_days", "absence_rate", "sick_rate"]
    )
    for row in rows:
        writer.writerow(
            [
                row.month.isoformat(),
                row.headcount,
                row.workdays,
                *[row.days_by_kind[k] for k in kinds],
                row.total_days,
                f"{row.absence_rate:.4f}",
                f"{row.sick_rate:.4f}",
            ]
        )
    return buffer.getvalue()


# --- coverage heatmap --------------------------------------------------------------------------


@dataclass
class CoverageCell:
    staffed: int = 0
    required: int = 0

    @property
    def gap(self) -> int:
        return max(self.required - self.staffed, 0)


@dataclass
class CoverageReport:
    days: list[date]
    hours: list[int]
    cells: dict[tuple[date, int], CoverageCell]
    max_staffed: int
    total_gap_hours: int
    department_id: int | None

    def cell(self, day: date, hour: int) -> CoverageCell:
        return self.cells.get((day, hour), CoverageCell())

    def day_totals(self, day: date) -> dict[str, int]:
        staffed = sum(self.cell(day, h).staffed for h in self.hours)
        required = sum(self.cell(day, h).required for h in self.hours)
        gap = sum(self.cell(day, h).gap for h in self.hours)
        return {"staffed": staffed, "required": required, "gap": gap}


def _overlaps_hour(start: datetime, end: datetime, day: date, hour: int) -> bool:
    h0 = local_datetime(day, datetime.min.time()) + timedelta(hours=hour)
    h1 = h0 + timedelta(hours=1)
    return start < h1 and end > h0


def coverage(
    session: Session,
    days: int = 7,
    start: date | None = None,
    department_id: int | None = None,
) -> CoverageReport:
    first = start or today()
    day_list = iter_days(first, first + timedelta(days=max(days, 1) - 1))
    hours = list(range(24))
    cells: dict[tuple[date, int], CoverageCell] = {}
    templates = [
        t
        for t in session.scalars(select(ScheduleTemplate))
        if department_id is None or t.department_id == department_id
    ]
    tz = get_timezone()
    for day in day_list:
        lo, hi = day_window(day)
        shifts = [
            s
            for s in scheduling.list_shifts(session, lo, hi, department_id=department_id)
            if s.employee_id is not None and s.status != ShiftStatus.CANCELLED
        ]
        for hour in hours:
            cell = CoverageCell()
            for shift in shifts:
                if _overlaps_hour(shift.starts_at, shift.ends_at, day, hour):
                    cell.staffed += 1
            for template in templates:
                if template.weekday != day.weekday():
                    continue
                t_start = datetime.combine(day, template.start_time, tzinfo=tz)
                t_end = datetime.combine(day, template.end_time, tzinfo=tz)
                if t_end <= t_start:
                    t_end += timedelta(days=1)
                if _overlaps_hour(t_start, t_end, day, hour):
                    cell.required += template.headcount
            if cell.staffed or cell.required:
                cells[(day, hour)] = cell
    max_staffed = max((c.staffed for c in cells.values()), default=0)
    total_gap = sum(c.gap for c in cells.values())
    return CoverageReport(
        days=day_list,
        hours=hours,
        cells=cells,
        max_staffed=max_staffed,
        total_gap_hours=total_gap,
        department_id=department_id,
    )


# --- digest for e-mail -----------------------------------------------------------------------


def text_digest(session: Session, months: int = 3, as_of: date | None = None) -> str:
    as_of = as_of or today()
    cost = labour_cost(session, months=months, as_of=as_of)
    leave = absence(session, months=months, as_of=as_of)
    cover = coverage(session, days=7, start=as_of)
    rules = payroll_rules(session)
    currency = rules.currency
    lines = [f"Nexum insight digest - {as_of:%d %b %Y}", ""]
    lines.append(f"Labour cost {month_label(cost.current_month)}: {cost.current_cost} {currency}")
    if cost.budget_total:
        share = float(cost.current_cost / cost.budget_total)
        lines.append(
            f"Budget (departments with one): {cost.budget_total} {currency} ({share:.0%} used)"
        )
    for budget_row in cost.rows:
        if budget_row["budget"] is not None:
            flag = " OVER BUDGET" if budget_row["over"] else ""
            lines.append(
                f"  {budget_row['name']}: {budget_row['cost']} of {budget_row['budget']}{flag}"
            )
        else:
            lines.append(f"  {budget_row['name']}: {budget_row['cost']}")
    lines.append("")
    lines.append("Monthly totals (gross / overtime h / premium h):")
    for month in cost.months:
        total = cost.totals[month]
        mark = " (estimate)" if total.estimated else ""
        lines.append(
            f"  {month_label(month)}: {payroll.money(total.gross)} / {total.overtime_hours} h / "
            f"{total.premium_hours} h{mark}"
        )
    lines.append("")
    lines.append("Absence (approved leave days, absence rate):")
    for month_row in leave:
        lines.append(
            f"  {month_label(month_row.month)}: {month_row.total_days} days, "
            f"{month_row.absence_rate:.1%}"
        )
    lines.append("")
    if cover.total_gap_hours:
        lines.append(
            f"Coverage next 7 days: {cover.total_gap_hours} staff-hour(s) below the templates"
        )
        for day in cover.days:
            totals = cover.day_totals(day)
            if totals["gap"]:
                lines.append(
                    f"  {day:%a %d %b}: {totals['staffed']}/{totals['required']} staff-hours"
                )
    else:
        lines.append("Coverage next 7 days: templates fully staffed")
    return "\n".join(lines)


__all__ = [
    "AbsenceMonth",
    "CostCell",
    "CoverageCell",
    "CoverageReport",
    "LabourCostReport",
    "absence",
    "absence_csv",
    "coverage",
    "days_between",
    "labour_cost",
    "labour_cost_csv",
    "month_label",
    "month_starts",
    "text_digest",
]

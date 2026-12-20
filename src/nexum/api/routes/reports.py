from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import PlainTextResponse

from nexum.api.deps import DbSession, ManagerUser
from nexum.services import reports
from nexum.services.payroll import money

router = APIRouter(prefix="/reports", tags=["reports"])


def _csv(body: str, filename: str) -> PlainTextResponse:
    return PlainTextResponse(
        body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/labour-cost")
def labour_cost(
    db: DbSession, _: ManagerUser, months: int = Query(default=6, ge=1, le=24)
) -> dict[str, Any]:
    report = reports.labour_cost(db, months=months)
    return {
        "months": [m.isoformat() for m in report.months],
        "current_month": report.current_month.isoformat(),
        "current_cost": str(report.current_cost),
        "budget_total": str(report.budget_total),
        "departments": [
            {
                "id": d["id"],
                "name": d["name"],
                "budget": str(d["budget"]) if d["budget"] is not None else None,
            }
            for d in report.departments
        ],
        "cells": [
            {
                "month": cell.month.isoformat(),
                "department_id": cell.department_id,
                "department": cell.department,
                "headcount": cell.headcount,
                "gross": str(money(cell.gross)),
                "overtime_amount": str(money(cell.overtime_amount)),
                "premium_amount": str(money(cell.premium_amount)),
                "regular_hours": str(cell.regular_hours),
                "overtime_hours": str(cell.overtime_hours),
                "premium_hours": str(cell.premium_hours),
                "estimated": cell.estimated,
            }
            for cell in report.cells.values()
        ],
        "totals": [
            {
                "month": month.isoformat(),
                "gross": str(money(total.gross)),
                "overtime_hours": str(total.overtime_hours),
                "premium_hours": str(total.premium_hours),
                "headcount": total.headcount,
                "estimated": total.estimated,
            }
            for month, total in report.totals.items()
        ],
        "budget_rows": [
            {
                **row,
                "cost": str(row["cost"]),
                "budget": str(row["budget"]) if row["budget"] is not None else None,
                "remaining": str(row["remaining"]) if row["remaining"] is not None else None,
            }
            for row in report.rows
        ],
    }


@router.get("/labour-cost.csv", response_class=PlainTextResponse)
def labour_cost_csv(
    db: DbSession, _: ManagerUser, months: int = Query(default=6, ge=1, le=24)
) -> PlainTextResponse:
    return _csv(reports.labour_cost_csv(reports.labour_cost(db, months=months)), "labour-cost.csv")


@router.get("/absence")
def absence(
    db: DbSession, _: ManagerUser, months: int = Query(default=6, ge=1, le=24)
) -> list[dict[str, Any]]:
    return [
        {
            "month": row.month.isoformat(),
            "headcount": row.headcount,
            "workdays": row.workdays,
            "days_by_kind": row.days_by_kind,
            "total_days": row.total_days,
            "absence_rate": round(row.absence_rate, 4),
            "sick_rate": round(row.sick_rate, 4),
        }
        for row in reports.absence(db, months=months)
    ]


@router.get("/absence.csv", response_class=PlainTextResponse)
def absence_csv(
    db: DbSession, _: ManagerUser, months: int = Query(default=6, ge=1, le=24)
) -> PlainTextResponse:
    return _csv(reports.absence_csv(reports.absence(db, months=months)), "absence.csv")


@router.get("/coverage")
def coverage(
    db: DbSession,
    _: ManagerUser,
    days: int = Query(default=7, ge=1, le=31),
    department_id: int | None = None,
    start: date | None = None,
) -> dict[str, Any]:
    report = reports.coverage(db, days=days, start=start, department_id=department_id)
    return {
        "days": [d.isoformat() for d in report.days],
        "hours": report.hours,
        "max_staffed": report.max_staffed,
        "total_gap_hours": report.total_gap_hours,
        "cells": [
            {
                "day": day.isoformat(),
                "hour": hour,
                "staffed": cell.staffed,
                "required": cell.required,
                "gap": cell.gap,
            }
            for (day, hour), cell in sorted(report.cells.items())
        ],
        "day_totals": [{"day": d.isoformat(), **report.day_totals(d)} for d in report.days],
    }

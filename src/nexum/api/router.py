from __future__ import annotations

from fastapi import APIRouter

from nexum.api.routes import (
    auth,
    automations,
    company,
    dashboard,
    employees,
    notifications,
    org,
    payroll,
    reports,
    schedule,
    shift_requests,
    time,
    timeoff,
)

api_router = APIRouter()
for module in (
    auth,
    company,
    org,
    employees,
    schedule,
    shift_requests,
    reports,
    timeoff,
    time,
    payroll,
    dashboard,
    automations,
    notifications,
):
    api_router.include_router(module.router)

"""Server-rendered pages. Thin handlers: parse the form, call a service, flash, redirect."""

from __future__ import annotations

import hmac
import json
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexum.api import deps
from nexum.api.deps import AdminUser, CurrentUser, DbSession, ManagerUser, OptionalUser
from nexum.automation import builder, get_engine
from nexum.automation import schedule as schedule_rules
from nexum.automation.actions import list_actions
from nexum.automation.engine import AutomationEngine
from nexum.config import get_settings
from nexum.errors import (
    AuthenticationError,
    NexumError,
    NotFoundError,
    PermissionDeniedError,
    TooManyRequestsError,
    ValidationError,
)
from nexum.models import (
    AutomationRule,
    AutomationRun,
    AvailabilityKind,
    AvailabilityRule,
    Employee,
    EmploymentType,
    PayPeriodStatus,
    Payslip,
    PayType,
    Role,
    ScheduleTemplate,
    ShiftRequestStatus,
    ShiftStatus,
    TimeEntry,
    TimeEntryStatus,
    TimeOffKind,
    TimeOffRequest,
    TimeOffStatus,
    TriggerType,
    User,
)
from nexum.models.types import utcnow
from nexum.services import (
    audit,
    auth,
    bookkeeping,
    company,
    dashboard,
    ical,
    mailer,
    notifications,
    payroll,
    payslips,
    people,
    reports,
    scheduling,
    sso,
    time_tracking,
)
from nexum.services.calendar import (
    COMMON_TIMEZONES,
    local_date,
    localize,
    today,
    week_start,
    week_window,
)
from nexum.services.events import EVENT_NAMES, commit_and_dispatch
from nexum.web import charts
from nexum.web.templating import CSRF_KEY, flash, fmt_money, render


async def verify_csrf(request: Request) -> None:
    """Every state-changing web request must carry the session's CSRF token."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    expected = request.session.get(CSRF_KEY)
    form = await request.form()
    supplied = form.get("csrf_token")
    if (
        not isinstance(expected, str)
        or not isinstance(supplied, str)
        or not hmac.compare_digest(supplied, expected)
    ):
        raise PermissionDeniedError(
            "This form has expired or was tampered with. Reload the page and try again."
        )


web_router = APIRouter(include_in_schema=False, dependencies=[Depends(verify_csrf)])

FormStr = Annotated[str, Form()]
FormOptStr = Annotated[str | None, Form()]
FormInt = Annotated[int, Form()]
FormOptInt = Annotated[int | None, Form()]


# --- helpers --------------------------------------------------------------------------------


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


def render_error(request: Request, exc: NexumError) -> Response:
    return render(request, "error.html", status_code=exc.status_code, error=exc, title="Error")


def parse_date(value: str | None, field: str) -> date:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError as exc:
        raise ValidationError(f"{field}: enter a date as YYYY-MM-DD") from exc


def parse_datetime(value: str | None, field: str) -> datetime:
    """Accept ``datetime-local`` input (``2026-09-07T08:00``) as company local time."""
    try:
        parsed = datetime.fromisoformat((value or "").strip())
    except ValueError as exc:
        raise ValidationError(f"{field}: enter a date and time") from exc
    return localize(parsed)


def parse_time(value: str | None, field: str) -> time:
    try:
        return time.fromisoformat((value or "").strip())
    except ValueError as exc:
        raise ValidationError(f"{field}: enter a time as HH:MM") from exc


def parse_decimal(value: str | None, field: str, default: str = "0") -> Decimal:
    raw = (value or "").strip() or default
    try:
        return Decimal(raw.replace(" ", "").replace(",", "."))
    except InvalidOperation as exc:
        raise ValidationError(f"{field}: enter a number") from exc


def parse_json(value: str | None, field: str, default: Any) -> Any:
    raw = (value or "").strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"{field}: invalid JSON ({exc.msg} at position {exc.pos})") from exc


def week_from_query(request: Request) -> date:
    raw = request.query_params.get("week")
    if raw:
        try:
            return week_start(date.fromisoformat(raw))
        except ValueError:
            pass
    return week_start(today())


def int_query(request: Request, name: str) -> int | None:
    raw = request.query_params.get(name)
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


def guarded(request: Request, db: Session, back: str, work: Callable[[], str]) -> RedirectResponse:
    """Run ``work`` (which returns a success message), commit + dispatch events, flash, redirect."""
    try:
        message = work()
        commit_and_dispatch(db)
    except NexumError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return redirect(back)
    if message:
        flash(request, message)
    return redirect(back)


def home_for(user: User) -> str:
    return "/dashboard" if user.has_role(Role.MANAGER) else "/me"


# --- auth -----------------------------------------------------------------------------------


def client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


@web_router.get("/", response_class=HTMLResponse)
def index(db: DbSession, user: OptionalUser) -> Response:
    if user is None:
        return redirect("/setup" if company.needs_setup(db) else "/login")
    return redirect(home_for(user))


@web_router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: DbSession, user: OptionalUser) -> Response:
    if user is not None:
        return redirect(home_for(user))
    if company.needs_setup(db):
        return redirect("/setup")
    return render(request, "login.html", title="Sign in", next=request.query_params.get("next", ""))


@web_router.post("/login")
def login_submit(
    request: Request, db: DbSession, email: FormStr, password: FormStr, next: FormOptStr = None
) -> Response:
    try:
        user = auth.authenticate(db, email, password, client_ip=client_ip(request))
    except (AuthenticationError, TooManyRequestsError) as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return redirect("/login")
    db.commit()
    deps.login(request, user)
    target = next if next and next.startswith("/") and not next.startswith("//") else home_for(user)
    return redirect(target)


# --- first-run setup -------------------------------------------------------------------------


@web_router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, db: DbSession) -> Response:
    if not company.needs_setup(db):
        return redirect("/login")
    return render(
        request,
        "setup.html",
        title="Set up Nexum",
        timezones=COMMON_TIMEZONES,
        form={
            "name": "",
            "timezone": "UTC",
            "currency": "SEK",
            "admin_name": "",
            "admin_email": "",
        },
    )


@web_router.post("/setup")
def setup_submit(
    request: Request,
    db: DbSession,
    name: FormStr,
    timezone: FormStr,
    currency: FormStr,
    admin_name: FormStr,
    admin_email: FormStr,
    password: FormStr,
    password_confirm: FormStr,
) -> Response:
    if not company.needs_setup(db):
        raise PermissionDeniedError("Setup has already been completed")
    form = {
        "name": name,
        "timezone": timezone,
        "currency": currency,
        "admin_name": admin_name,
        "admin_email": admin_email,
    }
    try:
        if password != password_confirm:
            raise ValidationError("The passwords do not match")
        admin = company.setup_company(
            db,
            name=name,
            timezone=timezone,
            currency=currency,
            admin_email=admin_email,
            admin_name=admin_name,
            admin_password=password,
        )
        db.commit()
    except NexumError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return render(
            request,
            "setup.html",
            title="Set up Nexum",
            timezones=COMMON_TIMEZONES,
            form=form,
            status_code=422,
        )
    deps.login(request, admin)
    flash(request, f"Welcome to {name}! Add departments and employees to get started.")
    return redirect("/employees")


# --- passwords -------------------------------------------------------------------------------


@web_router.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request, db: DbSession) -> Response:
    email_ready = company.get_company(db).email_configured
    db.commit()
    return render(request, "forgot.html", title="Forgot password", email_ready=email_ready)


@web_router.post("/forgot")
def forgot_submit(request: Request, db: DbSession, email: FormStr) -> Response:
    auth.request_reset(db, email, reset_url_base=str(request.base_url))
    commit_and_dispatch(db)
    flash(request, "If that address has a login, a reset link is on its way.")
    return redirect("/login")


@web_router.get("/reset/{token}", response_class=HTMLResponse)
def reset_page(request: Request, db: DbSession, token: str) -> Response:
    if auth.find_valid_token(db, token) is None:
        return render(
            request,
            "error.html",
            title="Reset link expired",
            status_code=410,
            error=AuthenticationError("This reset link is invalid or has expired."),
        )
    return render(request, "reset.html", title="Choose a new password", token=token)


@web_router.post("/reset/{token}")
def reset_submit(
    request: Request, db: DbSession, token: str, password: FormStr, password_confirm: FormStr
) -> Response:
    if password != password_confirm:
        flash(request, "The passwords do not match", "error")
        return redirect(f"/reset/{token}")
    try:
        auth.reset_password(db, token, password)
        db.commit()
    except NexumError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return redirect(f"/reset/{token}")
    flash(request, "Password updated. Sign in with your new password.")
    return redirect("/login")


@web_router.get("/me/password", response_class=HTMLResponse)
def password_page(request: Request, db: DbSession, user: CurrentUser) -> Response:
    return render(request, "password.html", db=db, user=user, title="Change password")


@web_router.post("/me/password")
def password_submit(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    current_password: FormStr,
    new_password: FormStr,
    new_password_confirm: FormStr,
) -> Response:
    if new_password != new_password_confirm:
        flash(request, "The new passwords do not match", "error")
        return redirect("/me/password")
    try:
        auth.change_password(db, user, current_password, new_password)
        db.commit()
    except NexumError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return redirect("/me/password")
    deps.login(request, user)
    flash(request, "Password changed. Other devices have been signed out.")
    return redirect(home_for(user))


@web_router.get("/auth/sso/start")
def sso_start(request: Request, user: OptionalUser) -> Response:
    """Send the browser to the identity provider (single sign-on)."""
    settings = get_settings()
    if not settings.oidc_enabled:
        raise NotFoundError("Single sign-on is not configured")
    if user is not None:
        return redirect(home_for(user))
    try:
        url = sso.begin(
            settings,
            request.session,
            redirect_uri=sso.redirect_uri(settings, str(request.base_url)),
            next_url=request.query_params.get("next"),
        )
    except sso.SsoError as exc:
        flash(request, str(exc), "error")
        return redirect("/login")
    return redirect(url)


@web_router.get("/auth/sso/callback")
def sso_callback(request: Request, db: DbSession) -> Response:
    """Finish single sign-on: verify the provider's answer and open a session."""
    settings = get_settings()
    if not settings.oidc_enabled:
        raise NotFoundError("Single sign-on is not configured")
    try:
        user, next_url = sso.complete(
            db,
            settings,
            request.session,
            dict(request.query_params),
            redirect_uri=sso.redirect_uri(settings, str(request.base_url)),
        )
    except NexumError as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return redirect("/login")
    db.commit()
    deps.login(request, user)
    safe = next_url.startswith("/") and not next_url.startswith("//")
    return redirect(next_url if safe else home_for(user))


@web_router.post("/logout")
def logout(request: Request) -> Response:
    deps.logout(request)
    return redirect("/login")


# --- admin: dashboard -------------------------------------------------------------------------


@web_router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    data = dashboard.admin_overview(db)
    departments = dashboard.department_summary(db)
    cost = reports.labour_cost(db, months=2)
    db.commit()
    previous = cost.totals[cost.months[0]].gross if len(cost.months) > 1 else None
    return render(
        request,
        "dashboard.html",
        db=db,
        user=user,
        title="Dashboard",
        data=data,
        departments=departments,
        cost=cost,
        cost_previous=previous,
    )


# --- admin: employees & departments -------------------------------------------------------------


@web_router.get("/employees", response_class=HTMLResponse)
def employees_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    show_inactive = request.query_params.get("all") == "1"
    return render(
        request,
        "employees.html",
        db=db,
        user=user,
        title="Employees",
        employees=people.list_employees(db, active_only=not show_inactive),
        departments=people.list_departments(db),
        show_inactive=show_inactive,
        employment_types=EmploymentType.choices(),
        pay_types=PayType.choices(),
        roles=[Role.EMPLOYEE.value, Role.MANAGER.value, Role.ADMIN.value],
    )


@web_router.post("/departments")
def department_create(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    name: FormStr,
    cost_center: FormOptStr = None,
) -> Response:
    def work() -> str:
        people.create_department(db, name.strip(), (cost_center or "").strip() or None, actor=user)
        return f"Department '{name.strip()}' created"

    return guarded(request, db, "/employees", work)


@web_router.post("/employees")
def employee_create(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    first_name: FormStr,
    last_name: FormStr,
    email: FormStr,
    start_date: FormStr,
    department_id: FormOptStr = None,
    title: FormOptStr = None,
    employment_type: FormStr = "full_time",
    pay_type: FormStr = "monthly",
    monthly_salary: FormOptStr = None,
    hourly_rate: FormOptStr = None,
    weekly_hours: FormOptStr = None,
    login_password: FormOptStr = None,
    role: FormStr = "employee",
    skills: FormOptStr = None,
) -> Response:
    def work() -> str:
        wanted_role = Role(role)
        if wanted_role != Role.EMPLOYEE and not user.has_role(Role.ADMIN):
            raise ValidationError("Only admins can create manager or admin logins")
        employee = people.create_employee(
            db,
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            email=email.strip(),
            start_date=parse_date(start_date, "Start date"),
            department_id=int(department_id) if department_id else None,
            title=(title or "").strip() or None,
            employment_type=EmploymentType(employment_type),
            pay_type=PayType(pay_type),
            monthly_salary=parse_decimal(monthly_salary, "Monthly salary"),
            hourly_rate=parse_decimal(hourly_rate, "Hourly rate"),
            weekly_hours=parse_decimal(weekly_hours, "Weekly hours", "40"),
            login_password=(login_password or "").strip() or None,
            role=wanted_role,
            actor=user,
        )
        if skills:
            people.set_skills(db, employee, people.parse_skill_names(skills))
        return f"{employee.full_name} added"

    return guarded(request, db, "/employees", work)


@web_router.get("/employees/{employee_id}", response_class=HTMLResponse)
def employee_detail(
    request: Request, db: DbSession, user: ManagerUser, employee_id: int
) -> Response:
    employee = people.get_employee(db, employee_id)
    overview = dashboard.employee_overview(db, employee)
    db.commit()
    now = utcnow()
    recent_entries = time_tracking.entries_in_window(
        db, now - timedelta(days=30), now + timedelta(days=1), employee_id=employee.id
    )
    return render(
        request,
        "employee_detail.html",
        db=db,
        user=user,
        title=employee.full_name,
        employee=employee,
        o=overview,
        entries=recent_entries,
    )


@web_router.get("/employees/{employee_id}/edit", response_class=HTMLResponse)
def employee_edit(request: Request, db: DbSession, user: ManagerUser, employee_id: int) -> Response:
    employee = people.get_employee(db, employee_id)
    return render(
        request,
        "employee_edit.html",
        db=db,
        user=user,
        title=f"Edit {employee.full_name}",
        employee=employee,
        departments=people.list_departments(db),
        employment_types=EmploymentType.choices(),
        pay_types=PayType.choices(),
        roles=[Role.EMPLOYEE.value, Role.MANAGER.value, Role.ADMIN.value],
    )


@web_router.post("/employees/{employee_id}/edit")
def employee_update(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    employee_id: int,
    first_name: FormStr,
    last_name: FormStr,
    department_id: FormOptStr = None,
    title: FormOptStr = None,
    employment_type: FormStr = "full_time",
    pay_type: FormStr = "monthly",
    monthly_salary: FormOptStr = None,
    hourly_rate: FormOptStr = None,
    weekly_hours: FormOptStr = None,
    skills: FormOptStr = None,
    role: FormOptStr = None,
) -> Response:
    def work() -> str:
        employee = people.get_employee(db, employee_id)
        wanted_role = Role(role) if role else None
        if wanted_role is not None and not user.has_role(Role.ADMIN):
            wanted_role = None
        people.update_employee(
            db,
            employee,
            actor=user,
            skills=people.parse_skill_names(skills),
            role=wanted_role,
            first_name=first_name.strip(),
            last_name=last_name.strip(),
            department_id=int(department_id) if department_id else None,
            title=(title or "").strip() or None,
            employment_type=EmploymentType(employment_type),
            pay_type=PayType(pay_type),
            monthly_salary=parse_decimal(monthly_salary, "Monthly salary"),
            hourly_rate=parse_decimal(hourly_rate, "Hourly rate"),
            weekly_hours=parse_decimal(weekly_hours, "Weekly hours", "40"),
        )
        return "Employee updated"

    return guarded(request, db, f"/employees/{employee_id}", work)


@web_router.post("/employees/{employee_id}/reset-link")
def employee_reset_link(
    request: Request, db: DbSession, user: AdminUser, employee_id: int
) -> Response:
    employee = people.get_employee(db, employee_id)
    if employee.user is None or not employee.user.is_active:
        flash(request, "This employee has no active login", "error")
        return redirect(f"/employees/{employee_id}")
    raw = auth.create_reset_token(db, employee.user, created_by=user)
    db.commit()
    link = f"{str(request.base_url).rstrip('/')}/reset/{raw}"
    flash(request, f"Reset link (valid 2 hours, shown once): {link}")
    return redirect(f"/employees/{employee_id}")


@web_router.get("/employees/{employee_id}/export.json")
def employee_export(db: DbSession, user: AdminUser, employee_id: int) -> Response:
    from fastapi.responses import JSONResponse

    employee = people.get_employee(db, employee_id)
    audit.record(db, "employee.exported", "employee", employee.id, actor=user)
    db.commit()
    return JSONResponse(
        people.export_employee(db, employee),
        headers={"Content-Disposition": f'attachment; filename="employee-{employee.id}.json"'},
    )


@web_router.post("/employees/{employee_id}/anonymize")
def employee_anonymize(
    request: Request, db: DbSession, user: AdminUser, employee_id: int
) -> Response:
    def work() -> str:
        employee = people.get_employee(db, employee_id)
        people.anonymize_employee(db, employee, actor=user)
        return "Personal data erased; payroll history kept in anonymised form"

    return guarded(request, db, f"/employees/{employee_id}", work)


@web_router.post("/employees/{employee_id}/deactivate")
def employee_deactivate(
    request: Request, db: DbSession, user: ManagerUser, employee_id: int
) -> Response:
    def work() -> str:
        employee = people.get_employee(db, employee_id)
        people.deactivate_employee(db, employee, actor=user)
        return f"{employee.full_name} deactivated"

    return guarded(request, db, "/employees", work)


# --- admin: schedule ----------------------------------------------------------------------------


def _schedule_url(week: date, department_id: int | None) -> str:
    url = f"/schedule?week={week.isoformat()}"
    return f"{url}&department_id={department_id}" if department_id else url


@web_router.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    week = week_from_query(request)
    department_id = int_query(request, "department_id")
    ws, we = week_window(week)
    shifts = scheduling.list_shifts(db, ws, we, department_id=department_id)
    employees = people.list_employees(db, department_id=department_id)
    days = [week + timedelta(days=i) for i in range(7)]
    grid: dict[int | None, dict[date, list[Any]]] = {e.id: {d: [] for d in days} for e in employees}
    grid[None] = {d: [] for d in days}
    for shift in shifts:
        key = shift.employee_id if shift.employee_id in grid else None
        grid[key][local_date(shift.starts_at)].append(shift)
    open_shifts = [s for s in shifts if s.employee_id is None]
    candidates = {s.id: scheduling.candidate_employees(db, s) for s in open_shifts}
    hours = scheduling.week_hours_by_employee(db, ws, we)
    return render(
        request,
        "schedule.html",
        db=db,
        user=user,
        title="Schedule",
        week=week,
        prev_week=week - timedelta(days=7),
        next_week=week + timedelta(days=7),
        days=days,
        employees=employees,
        grid=grid,
        hours=hours,
        open_shifts=open_shifts,
        candidates=candidates,
        departments=people.list_departments(db),
        department_id=department_id,
        drafts=sum(1 for s in shifts if s.status == ShiftStatus.DRAFT),
        total_shifts=len(shifts),
    )


@web_router.post("/schedule/generate")
def schedule_generate(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    week: FormStr,
    department_id: FormOptStr = None,
) -> Response:
    monday = parse_date(week, "Week")
    dept = int(department_id) if department_id else None

    def work() -> str:
        created = scheduling.generate_week_from_templates(
            db, monday, department_id=dept, actor=user
        )
        return f"Generated {len(created)} draft shift(s) from templates"

    return guarded(request, db, _schedule_url(monday, dept), work)


@web_router.post("/schedule/auto-assign")
def schedule_auto_assign(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    week: FormStr,
    department_id: FormOptStr = None,
) -> Response:
    monday = parse_date(week, "Week")
    dept = int(department_id) if department_id else None

    def work() -> str:
        ws, we = week_window(monday)
        assigned = scheduling.auto_assign_open_shifts(db, ws, we, actor=user)
        return f"Auto-assigned {len(assigned)} shift(s)"

    return guarded(request, db, _schedule_url(monday, dept), work)


@web_router.post("/schedule/publish")
def schedule_publish(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    week: FormStr,
    department_id: FormOptStr = None,
) -> Response:
    monday = parse_date(week, "Week")
    dept = int(department_id) if department_id else None

    def work() -> str:
        ws, we = week_window(monday)
        count = scheduling.publish_shifts(
            db, scheduling.list_shifts(db, ws, we, department_id=dept), actor=user
        )
        return f"Published {count} shift(s); employees have been notified"

    return guarded(request, db, _schedule_url(monday, dept), work)


@web_router.post("/shifts")
def shift_create(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    department_id: FormInt,
    starts_at: FormStr,
    ends_at: FormStr,
    employee_id: FormOptStr = None,
    role_label: FormOptStr = None,
    publish: FormOptStr = None,
) -> Response:
    start = parse_datetime(starts_at, "Start")
    back = _schedule_url(week_start(local_date(start)), department_id)

    def work() -> str:
        department = people.get_department(db, department_id)
        employee = people.get_employee(db, int(employee_id)) if employee_id else None
        scheduling.create_shift(
            db,
            department=department,
            starts_at=start,
            ends_at=parse_datetime(ends_at, "End"),
            employee=employee,
            role_label=(role_label or "").strip() or None,
            status=ShiftStatus.PUBLISHED if publish else ShiftStatus.DRAFT,
            actor=user,
        )
        return "Shift created"

    return guarded(request, db, back, work)


def _shift_back(db: Session, shift_id: int) -> str:
    shift = scheduling.get_shift(db, shift_id)
    return _schedule_url(week_start(local_date(shift.starts_at)), None)


@web_router.post("/shifts/{shift_id}/assign")
def shift_assign(
    request: Request, db: DbSession, user: ManagerUser, shift_id: int, employee_id: FormInt
) -> Response:
    back = _shift_back(db, shift_id)

    def work() -> str:
        shift = scheduling.get_shift(db, shift_id)
        employee = people.get_employee(db, employee_id)
        scheduling.assign_shift(db, shift, employee, actor=user)
        return f"Assigned to {employee.full_name}"

    return guarded(request, db, back, work)


@web_router.post("/shifts/{shift_id}/unassign")
def shift_unassign(request: Request, db: DbSession, user: ManagerUser, shift_id: int) -> Response:
    back = _shift_back(db, shift_id)

    def work() -> str:
        scheduling.unassign_shift(db, scheduling.get_shift(db, shift_id), actor=user)
        return "Shift is now open"

    return guarded(request, db, back, work)


@web_router.post("/shifts/{shift_id}/cancel")
def shift_cancel(request: Request, db: DbSession, user: ManagerUser, shift_id: int) -> Response:
    back = _shift_back(db, shift_id)

    def work() -> str:
        scheduling.cancel_shift(db, scheduling.get_shift(db, shift_id), actor=user)
        return "Shift cancelled"

    return guarded(request, db, back, work)


@web_router.get("/templates", response_class=HTMLResponse)
def templates_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    stmt = select(ScheduleTemplate).order_by(ScheduleTemplate.weekday, ScheduleTemplate.start_time)
    return render(
        request,
        "templates.html",
        db=db,
        user=user,
        title="Schedule templates",
        templates_=list(db.scalars(stmt)),
        departments=people.list_departments(db),
    )


@web_router.post("/templates")
def template_create(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    department_id: FormInt,
    name: FormStr,
    start_time: FormStr,
    end_time: FormStr,
    weekdays: Annotated[list[int], Form()],
    headcount: FormInt = 1,
    role_label: FormOptStr = None,
    required_skill: FormOptStr = None,
) -> Response:
    def work() -> str:
        department = people.get_department(db, department_id)
        skill = None
        if required_skill and required_skill.strip():
            skill = people.get_or_create_skill(db, required_skill)
        for weekday in weekdays:
            scheduling.create_template(
                db,
                department=department,
                name=name.strip(),
                weekday=weekday,
                start_time=parse_time(start_time, "Start"),
                end_time=parse_time(end_time, "End"),
                headcount=headcount,
                role_label=(role_label or "").strip() or None,
                required_skill=skill,
            )
        return f"Added template for {len(weekdays)} weekday(s)"

    return guarded(request, db, "/templates", work)


@web_router.post("/templates/{template_id}/delete")
def template_delete(
    request: Request, db: DbSession, user: ManagerUser, template_id: int
) -> Response:
    def work() -> str:
        template = db.get(ScheduleTemplate, template_id)
        if template is None:
            raise NotFoundError("Template not found")
        db.delete(template)
        return "Template removed"

    return guarded(request, db, "/templates", work)


# --- admin: approvals ----------------------------------------------------------------------------


@web_router.get("/approvals", response_class=HTMLResponse)
def approvals_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    return render(
        request,
        "approvals.html",
        db=db,
        user=user,
        title="Approvals",
        time_off=people.list_time_off(db, status=TimeOffStatus.PENDING),
        entries=time_tracking.pending_entries(db),
        missing=time_tracking.shifts_missing_entries(db, utcnow() - timedelta(days=14), utcnow()),
        shift_requests=scheduling.list_shift_requests(db, status=ShiftRequestStatus.PENDING),
    )


@web_router.post("/shift-requests/{request_id}/decide")
def shift_request_decide(
    request: Request,
    db: DbSession,
    user: ManagerUser,
    request_id: int,
    decision: FormStr,
    note: FormOptStr = None,
) -> Response:
    def work() -> str:
        item = scheduling.get_shift_request(db, request_id)
        scheduling.decide_shift_request(
            db, item, approve=decision == "approve", actor=user, note=note
        )
        return f"{item.kind.value.title()} request {item.status.value}"

    return guarded(request, db, "/approvals", work)


@web_router.post("/time-off/{request_id}/decide")
def time_off_decide(
    request: Request, db: DbSession, user: ManagerUser, request_id: int, decision: FormStr
) -> Response:
    def work() -> str:
        item = db.get(TimeOffRequest, request_id)
        if item is None:
            raise NotFoundError("Request not found")
        people.decide_time_off(db, item, approve=decision == "approve", actor=user)
        return f"Request {item.status.value}"

    return guarded(request, db, "/approvals", work)


@web_router.post("/time/entries/{entry_id}/decide")
def entry_decide(
    request: Request, db: DbSession, user: ManagerUser, entry_id: int, decision: FormStr
) -> Response:
    def work() -> str:
        entry = time_tracking.get_entry(db, entry_id)
        time_tracking.decide_entry(db, entry, approve=decision == "approve", actor=user)
        return f"Time entry {entry.status.value}"

    return guarded(request, db, "/approvals", work)


# --- admin: payroll -----------------------------------------------------------------------------


@web_router.get("/payroll", response_class=HTMLResponse)
def payroll_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    current = payroll.current_period(db)
    db.commit()
    periods = payroll.list_periods(db)
    return render(
        request,
        "payroll.html",
        db=db,
        user=user,
        title="Payroll",
        periods=[(p, payroll.period_totals(p)) for p in periods],
        current=current,
    )


@web_router.post("/payroll/periods")
def payroll_period_create(
    request: Request, db: DbSession, user: AdminUser, start_date: FormStr, end_date: FormStr
) -> Response:
    def work() -> str:
        period = payroll.get_or_create_period(
            db, parse_date(start_date, "Start"), parse_date(end_date, "End")
        )
        return f"Pay period {period.label} ready"

    return guarded(request, db, "/payroll", work)


@web_router.get("/payroll/{period_id}", response_class=HTMLResponse)
def payroll_detail(request: Request, db: DbSession, user: ManagerUser, period_id: int) -> Response:
    period = payroll.get_period(db, period_id)
    return render(
        request,
        "payroll_detail.html",
        db=db,
        user=user,
        title=f"Payroll {period.label}",
        period=period,
        totals=payroll.period_totals(period),
        payslips=sorted(period.payslips, key=lambda p: p.employee.last_name),
    )


@web_router.get("/payroll/{period_id}/export.csv")
def payroll_export(db: DbSession, user: ManagerUser, period_id: int) -> Response:
    period = payroll.get_period(db, period_id)
    filename = f"payroll-{period.start_date}-{period.end_date}.csv"
    return PlainTextResponse(
        payroll.export_csv(period),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _render_payslip(request: Request, db: Session, user: User, payslip: Payslip) -> Response:
    return render(
        request,
        "payslip.html",
        db=db,
        user=user,
        title=f"Payslip {payslip.pay_period.label}",
        slip=payslip,
        period=payslip.pay_period,
        employee=payslip.employee,
        company_name=company.get_company(db).name,
    )


def _pdf_response(content: bytes, filename: str) -> Response:
    return Response(
        content,
        media_type=payslips.PDF_MIME,
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@web_router.get("/payroll/{period_id}/export.se")
def payroll_export_sie(db: DbSession, user: ManagerUser, period_id: int) -> Response:
    period = payroll.get_period(db, period_id)
    filename = f"payroll-{period.start_date}-{period.end_date}.se"
    return Response(
        bookkeeping.sie4(period, company.get_company(db)),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@web_router.get("/payroll/{period_id}/journal.csv")
def payroll_journal_csv(db: DbSession, user: ManagerUser, period_id: int) -> Response:
    period = payroll.get_period(db, period_id)
    entry = bookkeeping.journal(period, company.get_company(db))
    filename = f"payroll-journal-{period.start_date}-{period.end_date}.csv"
    return PlainTextResponse(
        bookkeeping.journal_csv(entry),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@web_router.get("/payroll/{period_id}/journal", response_class=HTMLResponse)
def payroll_journal(request: Request, db: DbSession, user: ManagerUser, period_id: int) -> Response:
    period = payroll.get_period(db, period_id)
    settings = company.get_company(db)
    entry = None if period.status == PayPeriodStatus.OPEN else bookkeeping.journal(period, settings)
    return render(
        request,
        "payroll_journal.html",
        db=db,
        user=user,
        title=f"Bookkeeping journal {period.label}",
        period=period,
        journal=entry,
        accounts=bookkeeping.accounts_for(settings),
        account_labels=bookkeeping.ACCOUNT_LABELS,
        rate=settings.employer_contribution_rate,
    )


@web_router.get("/payroll/{period_id}/payslips.pdf")
def payroll_payslips_pdf(db: DbSession, user: ManagerUser, period_id: int) -> Response:
    period = payroll.get_period(db, period_id)
    filename = f"payslips-{period.start_date}-{period.end_date}.pdf"
    return _pdf_response(payslips.period_pdf(period, company.get_company(db)), filename)


@web_router.get("/payroll/{period_id}/payslips/{payslip_id}.pdf")
def payroll_payslip_pdf(
    db: DbSession, user: ManagerUser, period_id: int, payslip_id: int
) -> Response:
    slip = db.get(Payslip, payslip_id)
    if slip is None or slip.pay_period_id != period_id:
        raise NotFoundError("Payslip not found")
    content = payslips.payslip_pdf(slip, company.get_company(db))
    return _pdf_response(content, payslips.payslip_filename(slip))


@web_router.get("/payroll/{period_id}/payslips/{payslip_id}", response_class=HTMLResponse)
def payroll_payslip(
    request: Request, db: DbSession, user: ManagerUser, period_id: int, payslip_id: int
) -> Response:
    slip = db.get(Payslip, payslip_id)
    if slip is None or slip.pay_period_id != period_id:
        raise NotFoundError("Payslip not found")
    return _render_payslip(request, db, user, slip)


@web_router.post("/payroll/{period_id}/{action}")
def payroll_action(
    request: Request, db: DbSession, user: AdminUser, period_id: int, action: str
) -> Response:
    def work() -> str:
        period = payroll.get_period(db, period_id)
        if action == "compute":
            slips = payroll.compute_payslips(db, period, actor=user)
            return f"Computed {len(slips)} payslip(s)"
        if action == "close":
            slips = payroll.close_period(db, period, actor=user)
            return f"Period closed with {len(slips)} payslip(s)"
        if action == "pay":
            payroll.mark_paid(db, period, actor=user)
            return "Period marked as paid"
        if action == "email":
            result = payslips.email_payslips(db, period, company.get_company(db), actor=user)
            return result.summary[0].upper() + result.summary[1:]
        raise NotFoundError("Unknown payroll action")

    return guarded(request, db, f"/payroll/{period_id}", work)


# --- admin: automations -------------------------------------------------------------------------


def _rule_or_404(db: Session, rule_id: int) -> AutomationRule:
    rule = db.get(AutomationRule, rule_id)
    if rule is None:
        raise NotFoundError("Automation rule not found")
    return rule


def describe_trigger(rule: AutomationRule) -> str:
    if rule.trigger_type == TriggerType.SCHEDULE:
        return schedule_rules.describe(rule.trigger_config)
    if rule.trigger_type == TriggerType.EVENT:
        return f"on {rule.event_name}"
    return "manual"


@web_router.get("/automations", response_class=HTMLResponse)
def automations_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    stmt = select(AutomationRule).order_by(AutomationRule.enabled.desc(), AutomationRule.name)
    rules = list(db.scalars(stmt))
    runs = list(db.scalars(select(AutomationRun).order_by(AutomationRun.id.desc()).limit(15)))
    return render(
        request,
        "automations.html",
        db=db,
        user=user,
        title="Automations",
        rules=rules,
        runs=runs,
        stats=dashboard.automation_stats(db),
        describe_trigger=describe_trigger,
    )


def trigger_config_from_form(trigger_type: TriggerType, form: dict[str, Any]) -> dict[str, Any]:
    """Build ``trigger_config`` from the structured trigger fields of the rule form."""
    if trigger_type == TriggerType.EVENT:
        return {"event": str(form.get("event") or "")}
    if trigger_type == TriggerType.MANUAL:
        return {}
    kind = str(form.get("schedule_kind") or "daily")
    config: dict[str, Any] = {"kind": kind}
    try:
        if kind == "interval":
            config["minutes"] = int(form.get("interval_minutes") or 60)
        elif kind == "hourly":
            config["minute"] = int(form.get("hourly_minute") or 0)
        else:
            config["at"] = str(form.get("at") or "07:00")
            if kind == "weekly":
                config["weekday"] = int(form.get("weekday") or 0)
            if kind == "monthly":
                config["day"] = int(form.get("day") or 1)
    except ValueError as exc:
        raise ValidationError("Schedule fields must be whole numbers") from exc
    return config


def form_from_rule(rule: AutomationRule | None) -> dict[str, Any]:
    if rule is None:
        return {
            "trigger_type": "schedule",
            "schedule_kind": "daily",
            "at": "07:00",
            "actions": json.dumps(DEFAULT_ACTIONS, indent=2),
            **builder_form([], DEFAULT_ACTIONS),
        }
    config = rule.trigger_config
    return {
        "name": rule.name,
        "description": rule.description or "",
        "trigger_type": rule.trigger_type.value,
        "schedule_kind": config.get("kind", "daily"),
        "interval_minutes": config.get("minutes", 60),
        "hourly_minute": config.get("minute", 0),
        "at": config.get("at", "07:00"),
        "weekday": config.get("weekday", 0),
        "day": config.get("day", 1),
        "event": config.get("event", ""),
        "conditions": json.dumps(rule.conditions, indent=2),
        "actions": json.dumps(rule.actions, indent=2),
        "estimated_minutes_saved": rule.estimated_minutes_saved,
        "enabled": rule.enabled,
        **builder_form(rule.conditions, rule.actions),
    }


DEFAULT_ACTIONS: list[dict[str, Any]] = [
    {
        "type": "notify_role",
        "params": {"role": "manager", "title": "Heads up: {event_name}", "body": "{event}"},
    }
]


def builder_form(conditions: Any, actions: Any) -> dict[str, Any]:
    """Rows for the structured editor; falls back to the JSON view for nested conditions."""
    rows, match, representable = builder.condition_rows(conditions)
    return {
        "cond_rows": rows,
        "conditions_match": match,
        "act_rows": builder.action_rows(actions),
        "use_json": not representable,
        "needs_json": not representable,
    }


def _render_rule_form(
    request: Request,
    db: Session,
    user: User,
    *,
    rule: AutomationRule | None,
    form: dict[str, Any],
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "automation_form.html",
        db=db,
        user=user,
        title="Edit automation" if rule else "New automation",
        status_code=status_code,
        rule=rule,
        actions=list_actions(),
        events=EVENT_NAMES,
        schedule_kinds=schedule_rules.KINDS,
        weekdays=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        form=form,
        action_specs={spec.name: spec for spec in list_actions()},
        operator_labels=builder.OPERATOR_LABELS,
        field_suggestions=builder.FIELD_SUGGESTIONS,
        param_options=builder.param_options,
        param_kind=builder.param_kind,
    )


async def _save_rule_from_form(
    request: Request, db: Session, user: User, rule: AutomationRule | None
) -> Response:
    raw = await request.form()
    form: dict[str, Any] = {k: v for k, v in raw.items() if isinstance(v, str)}
    use_json = form.get("use_json") == "1" or not builder.has_builder_fields(form)
    form.update(
        {
            "cond_rows": builder.raw_condition_rows(form),
            "act_rows": builder.raw_action_rows(form),
            "use_json": use_json,
            "needs_json": False,
        }
    )
    try:
        trig = TriggerType(str(form.get("trigger_type") or "schedule"))
        config = trigger_config_from_form(trig, form)
        if use_json:
            conds = parse_json(form.get("conditions"), "Conditions", [])
            acts = parse_json(form.get("actions"), "Actions", [])
        else:
            conds = builder.conditions_from_form(form)
            acts = builder.actions_from_form(form)
            form["conditions"] = json.dumps(conds, indent=2)
            form["actions"] = json.dumps(acts, indent=2)
        name = str(form.get("name") or "").strip()
        if not name:
            raise ValidationError("Name is required")
        AutomationEngine.validate_rule(trig, config, conds, acts)
        minutes = int(parse_decimal(form.get("estimated_minutes_saved"), "Minutes saved"))
        if rule is None:
            rule = AutomationRule(name=name)
            db.add(rule)
        rule.name = name
        rule.description = str(form.get("description") or "").strip() or None
        rule.trigger_type = trig
        rule.trigger_config = config
        rule.conditions = conds
        rule.actions = acts
        rule.estimated_minutes_saved = minutes
        rule.enabled = form.get("enabled", "1") == "1"
        rule.next_run_at = None
        db.flush()
        audit.record(
            db,
            "automation.rule_updated" if rule.run_count else "automation.rule_created",
            "automation_rule",
            rule.id,
            actor=user,
        )
        db.commit()
    except (NexumError, ValueError) as exc:
        db.rollback()
        flash(request, str(exc), "error")
        return _render_rule_form(request, db, user, rule=rule, form=form, status_code=422)
    flash(request, f"Automation '{rule.name}' saved")
    return redirect(f"/automations/{rule.id}")


@web_router.get("/automations/report", response_class=HTMLResponse)
def automations_report_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    days = int_query(request, "days") or 30
    return render(
        request,
        "automation_report.html",
        db=db,
        user=user,
        title="Automation report",
        report=dashboard.automation_report(db, days=days),
    )


@web_router.get("/automations/new", response_class=HTMLResponse)
def automation_new(request: Request, db: DbSession, user: AdminUser) -> Response:
    return _render_rule_form(request, db, user, rule=None, form=form_from_rule(None))


@web_router.get("/automations/{rule_id}/edit", response_class=HTMLResponse)
def automation_edit(request: Request, db: DbSession, user: AdminUser, rule_id: int) -> Response:
    rule = _rule_or_404(db, rule_id)
    return _render_rule_form(request, db, user, rule=rule, form=form_from_rule(rule))


@web_router.post("/automations/{rule_id}/edit")
async def automation_edit_save(
    request: Request, db: DbSession, user: AdminUser, rule_id: int
) -> Response:
    return await _save_rule_from_form(request, db, user, _rule_or_404(db, rule_id))


@web_router.post("/automations/{rule_id}/dry-run")
def automation_dry_run(
    request: Request, db: DbSession, user: ManagerUser, rule_id: int
) -> Response:
    rule = _rule_or_404(db, rule_id)
    db.commit()
    run = get_engine().run_rule_id(rule.id, manual=True, dry_run=True)
    level = "success" if run.status.value != "failed" else "error"
    flash(request, f"Dry run {run.status.value}: {' | '.join(run.log)}", level)
    return redirect(f"/automations/{rule_id}")


@web_router.post("/automations/{rule_id}/duplicate")
def automation_duplicate(
    request: Request, db: DbSession, user: AdminUser, rule_id: int
) -> Response:
    source = _rule_or_404(db, rule_id)
    copy = AutomationRule(
        name=f"{source.name} (copy)",
        description=source.description,
        enabled=False,
        trigger_type=source.trigger_type,
        trigger_config=dict(source.trigger_config),
        conditions=list(source.conditions),
        actions=list(source.actions),
        estimated_minutes_saved=source.estimated_minutes_saved,
    )
    db.add(copy)
    db.flush()
    audit.record(
        db, "automation.rule_duplicated", "automation_rule", copy.id, actor=user, source=source.id
    )
    db.commit()
    flash(request, "Copy created (disabled). Edit it, then enable it.")
    return redirect(f"/automations/{copy.id}/edit")


@web_router.post("/automations/new")
async def automation_create(request: Request, db: DbSession, user: AdminUser) -> Response:
    return await _save_rule_from_form(request, db, user, None)


@web_router.get("/automations/{rule_id}", response_class=HTMLResponse)
def automation_detail(request: Request, db: DbSession, user: ManagerUser, rule_id: int) -> Response:
    rule = _rule_or_404(db, rule_id)
    runs = list(
        db.scalars(
            select(AutomationRun)
            .where(AutomationRun.rule_id == rule.id)
            .order_by(AutomationRun.id.desc())
            .limit(50)
        )
    )
    return render(
        request,
        "automation_detail.html",
        db=db,
        user=user,
        title=rule.name,
        rule=rule,
        runs=runs,
        trigger_text=describe_trigger(rule),
        condition_lines=builder.describe_conditions(rule.conditions),
        action_items=builder.action_rows(rule.actions),
    )


@web_router.post("/automations/{rule_id}/toggle")
def automation_toggle(request: Request, db: DbSession, user: AdminUser, rule_id: int) -> Response:
    def work() -> str:
        rule = _rule_or_404(db, rule_id)
        rule.enabled = not rule.enabled
        rule.next_run_at = None
        audit.record(
            db,
            "automation.rule_toggled",
            "automation_rule",
            rule.id,
            actor=user,
            enabled=rule.enabled,
        )
        return f"'{rule.name}' {'enabled' if rule.enabled else 'disabled'}"

    return guarded(request, db, "/automations", work)


@web_router.post("/automations/{rule_id}/run")
def automation_run(request: Request, db: DbSession, user: ManagerUser, rule_id: int) -> Response:
    rule = _rule_or_404(db, rule_id)
    db.commit()
    run = get_engine().run_rule_id(rule.id, manual=True)
    level = "success" if run.status.value == "success" else "error"
    flash(request, f"Run finished: {run.status.value} ({'; '.join(run.log[-3:])})", level)
    return redirect(f"/automations/{rule_id}")


@web_router.post("/automations/{rule_id}/delete")
def automation_delete(request: Request, db: DbSession, user: AdminUser, rule_id: int) -> Response:
    def work() -> str:
        rule = _rule_or_404(db, rule_id)
        audit.record(
            db, "automation.rule_deleted", "automation_rule", rule.id, actor=user, name=rule.name
        )
        db.delete(rule)
        return f"'{rule.name}' deleted"

    return guarded(request, db, "/automations", work)


# --- admin: reports ------------------------------------------------------------------------------


def _clamp(value: int | None, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    return max(low, min(high, value))


ABSENCE_LABELS = {
    "vacation": "Vacation",
    "sick": "Sick",
    "parental": "Parental",
    "unpaid": "Unpaid",
    "other": "Other",
}


def _money_label(value: float) -> str:
    return fmt_money(value)


def _hours_label(value: float) -> str:
    return f"{value:g} h"


def _count_label(value: float) -> str:
    return f"{value:g}"


@web_router.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, db: DbSession, user: ManagerUser) -> Response:
    months = _clamp(int_query(request, "months"), 6, 1, 24)
    days = _clamp(int_query(request, "days"), 7, 1, 31)
    department_id = int_query(request, "department_id")
    cost = reports.labour_cost(db, months=months)
    leave = reports.absence(db, months=months)
    cover = reports.coverage(db, days=days, department_id=department_id)
    rules = payroll.payroll_rules(db)
    db.commit()

    labels = [reports.month_label(m) for m in cost.months]
    dept_series: list[charts.Series] = []
    for index, dept in enumerate(cost.departments):
        values = []
        for month in cost.months:
            cell = cost.cell(month, dept["id"])
            values.append(float(cell.gross) if cell else 0.0)
        dept_series.append(charts.Series(dept["name"], charts.slot_color(index), values))
    unassigned = []
    for month in cost.months:
        cell = cost.cell(month, None)
        unassigned.append(float(cell.gross) if cell else 0.0)
    if any(unassigned):
        dept_series.append(charts.Series("Unassigned", charts.OTHER, unassigned))
    cost_chart = charts.stacked_bars(
        labels, dept_series, fmt=_money_label, aria_label="Labour cost by month and department"
    )
    hours_chart = charts.line_chart(
        labels,
        [
            charts.Series(
                "Overtime",
                charts.slot_color(0),
                [float(cost.totals[m].overtime_hours) for m in cost.months],
            ),
            charts.Series(
                "Premium",
                charts.slot_color(1),
                [float(cost.totals[m].premium_hours) for m in cost.months],
            ),
        ],
        width=560,
        height=240,
        fmt=_hours_label,
        aria_label="Overtime and premium hours by month",
    )
    absence_kinds = [k for k in ABSENCE_LABELS if any(r.days_by_kind[k] for r in leave)]
    absence_series = [
        charts.Series(
            ABSENCE_LABELS[kind],
            charts.slot_color(list(ABSENCE_LABELS).index(kind)),
            [float(row.days_by_kind[kind]) for row in leave],
        )
        for kind in absence_kinds
    ]
    absence_chart = charts.stacked_bars(
        labels, absence_series, fmt=_count_label, aria_label="Approved leave days by month"
    )
    heat_rows = []
    for day in cover.days:
        cells = []
        for hour in cover.hours:
            cell_c = cover.cell(day, hour)
            cells.append(
                {
                    "hour": hour,
                    "staffed": cell_c.staffed,
                    "required": cell_c.required,
                    "gap": cell_c.gap,
                    "color": charts.sequential_color(cell_c.staffed, cover.max_staffed),
                }
            )
        heat_rows.append({"day": day, "cells": cells, "totals": cover.day_totals(day)})
    heat_scale = [
        (level, charts.sequential_color(level, cover.max_staffed))
        for level in range(cover.max_staffed + 1)
    ]
    current_total = cost.totals[cost.current_month]
    previous_total = cost.totals[cost.months[-2]] if len(cost.months) > 1 else None
    return render(
        request,
        "reports.html",
        db=db,
        user=user,
        title="Reports",
        months=months,
        days=days,
        department_id=department_id,
        departments=people.list_departments(db),
        currency=rules.currency,
        cost=cost,
        labels=labels,
        dept_series=dept_series,
        cost_chart=cost_chart,
        cost_legend=charts.legend(dept_series),
        hours_chart=hours_chart,
        absence=leave,
        absence_chart=absence_chart,
        absence_legend=charts.legend(absence_series),
        absence_kinds=absence_kinds,
        absence_labels=ABSENCE_LABELS,
        cover=cover,
        heat_rows=heat_rows,
        heat_scale=heat_scale,
        current_total=current_total,
        previous_total=previous_total,
        month_label=reports.month_label,
    )


@web_router.post("/departments/{department_id}/budget")
def department_budget(
    request: Request,
    db: DbSession,
    user: AdminUser,
    department_id: int,
    monthly_budget: FormOptStr = None,
    cost_center: FormOptStr = None,
) -> Response:
    def work() -> str:
        department = people.get_department(db, department_id)
        raw = (monthly_budget or "").strip()
        people.update_department(
            db,
            department,
            actor=user,
            cost_center=cost_center,
            monthly_budget=parse_decimal(raw, "Budget") if raw else None,
            clear_budget=not raw,
        )
        return f"Budget for {department.name} {'cleared' if not raw else 'saved'}"

    return guarded(request, db, "/reports#budgets", work)


# --- admin: company settings ---------------------------------------------------------------------


@web_router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, db: DbSession, user: AdminUser) -> Response:
    row = company.get_company(db)
    db.commit()
    return render(
        request,
        "settings.html",
        db=db,
        user=user,
        title="Settings",
        c=row,
        timezones=COMMON_TIMEZONES,
        accounts=bookkeeping.accounts_for(row),
        account_labels=bookkeeping.ACCOUNT_LABELS,
    )


@web_router.post("/settings")
async def settings_save(request: Request, db: DbSession, user: AdminUser) -> Response:
    form = await request.form()

    def text(name: str) -> str | None:
        value = form.get(name)
        return value.strip() if isinstance(value, str) else None

    def work() -> str:
        changes: dict[str, Any] = {
            "name": text("name") or "My company",
            "timezone": text("timezone") or "UTC",
            "currency": text("currency") or "SEK",
            "default_weekly_hours": text("default_weekly_hours") or "40",
            "weekly_overtime_threshold_hours": text("weekly_overtime_threshold_hours") or "40",
            "overtime_multiplier": text("overtime_multiplier") or "1.5",
            "pay_period_type": text("pay_period_type") or "monthly",
            "biweekly_anchor": text("biweekly_anchor") or "",
            "rounding_minutes": text("rounding_minutes") or "0",
            "auto_break_minutes": text("auto_break_minutes") or "0",
            "auto_break_after_hours": text("auto_break_after_hours") or "6",
            "vacation_days_per_year": text("vacation_days_per_year") or "25",
            "premium_rules": parse_json(text("premium_rules"), "Premium windows", []),
            "holidays": parse_json(text("holidays"), "Holidays", []),
            "email_notifications_enabled": form.get("email_notifications_enabled") == "1",
            "smtp_host": text("smtp_host") or None,
            "smtp_port": text("smtp_port") or "587",
            "smtp_username": text("smtp_username") or None,
            "smtp_from": text("smtp_from") or None,
            "smtp_use_tls": form.get("smtp_use_tls") == "1",
        }
        if text("smtp_password"):
            changes["smtp_password"] = text("smtp_password")
        changes["org_number"] = text("org_number") or None
        changes["employer_contribution_rate"] = text("employer_contribution_rate") or "31.42"
        changes["bookkeeping_accounts"] = {
            key: text(f"account_{key}") or "" for key in bookkeeping.DEFAULT_ACCOUNTS
        }
        company.update_company(db, actor=user, **changes)
        return "Settings saved"

    return guarded(request, db, "/settings", work)


@web_router.post("/settings/test-email")
def settings_test_email(request: Request, db: DbSession, user: AdminUser, to: FormStr) -> Response:
    row = company.get_company(db)
    try:
        sent = mailer.send(
            row, to, "Nexum test e-mail", "If you can read this, e-mail delivery works."
        )
    except Exception as exc:  # SMTP errors are the whole point of the button
        flash(request, f"Sending failed: {exc}", "error")
        return redirect("/settings")
    flash(
        request,
        f"Test e-mail sent to {to}" if sent else "E-mail is not configured",
        "success" if sent else "error",
    )
    return redirect("/settings")


# --- employee self-service ------------------------------------------------------------------------


def _employee_or_notice(request: Request, db: Session, user: User) -> Employee | Response:
    if user.employee is None:
        return render(request, "no_employee.html", db=db, user=user, title="My page")
    return user.employee


@web_router.get("/me", response_class=HTMLResponse)
def me_page(request: Request, db: DbSession, user: CurrentUser) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    overview = dashboard.employee_overview(db, employee)
    db.commit()
    return render(request, "me.html", db=db, user=user, title="My page", o=overview)


@web_router.post("/me/clock-in")
def me_clock_in(request: Request, db: DbSession, user: CurrentUser) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        time_tracking.clock_in(db, user.employee, utcnow())
        return "Clocked in"

    return guarded(request, db, "/me", work)


@web_router.post("/me/clock-out")
def me_clock_out(
    request: Request, db: DbSession, user: CurrentUser, break_minutes: FormInt = 0
) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        entry = time_tracking.open_entry(db, user.employee.id)
        if entry is None:
            raise ValidationError("You are not clocked in")
        time_tracking.clock_out(db, entry, utcnow(), break_minutes=break_minutes)
        return f"Clocked out: {entry.worked_hours:.2f} h submitted for approval"

    return guarded(request, db, "/me", work)


@web_router.get("/me/shifts", response_class=HTMLResponse)
def me_shifts(request: Request, db: DbSession, user: CurrentUser) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    now = utcnow()
    mine = scheduling.list_shifts(
        db,
        now,
        now + timedelta(days=28),
        employee_id=employee.id,
        statuses=(ShiftStatus.PUBLISHED,),
    )
    pending = [
        r
        for r in scheduling.list_shift_requests(db, employee_id=employee.id, limit=50)
        if r.status == ShiftRequestStatus.PENDING
    ]
    pending_shift_ids = {r.shift_id for r in pending}
    colleagues = [
        e
        for e in people.list_employees(db, department_id=employee.department_id)
        if e.id != employee.id
    ]
    return render(
        request,
        "me_shifts.html",
        db=db,
        user=user,
        title="My shifts",
        employee=employee,
        mine=mine,
        claimable=scheduling.claimable_shifts(db, employee, now, now + timedelta(days=14)),
        pending=pending,
        pending_shift_ids=pending_shift_ids,
        history=scheduling.list_shift_requests(db, employee_id=employee.id, limit=10),
        colleagues=colleagues,
        calendar_url=f"/calendar/{employee.calendar_token}.ics",
    )


@web_router.post("/me/shifts/{shift_id}/{action}")
def me_shift_request(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    shift_id: int,
    action: str,
    target_employee_id: FormOptStr = None,
    note: FormOptStr = None,
) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        shift = scheduling.get_shift(db, shift_id)
        if action == "claim":
            scheduling.request_claim(db, user.employee, shift, note=note)
            return "Claim sent; it is approved automatically when nothing conflicts"
        if action == "drop":
            scheduling.request_drop(db, user.employee, shift, note=note)
            return "Drop request sent to your manager"
        if action == "transfer":
            if not target_employee_id:
                raise ValidationError("Pick a colleague to hand the shift to")
            target = people.get_employee(db, int(target_employee_id))
            scheduling.request_transfer(db, user.employee, shift, target, note=note)
            return f"Hand-over to {target.full_name} sent to your manager"
        raise NotFoundError("Unknown request type")

    return guarded(request, db, "/me/shifts", work)


@web_router.post("/me/shift-requests/{request_id}/cancel")
def me_shift_request_cancel(
    request: Request, db: DbSession, user: CurrentUser, request_id: int
) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        scheduling.cancel_shift_request(
            db, scheduling.get_shift_request(db, request_id), user.employee
        )
        return "Request cancelled"

    return guarded(request, db, "/me/shifts", work)


@web_router.get("/me/availability", response_class=HTMLResponse)
def me_availability(request: Request, db: DbSession, user: CurrentUser) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    return render(
        request,
        "me_availability.html",
        db=db,
        user=user,
        title="My availability",
        employee=employee,
        rules=employee.availability,
        kinds=AvailabilityKind.choices(),
    )


@web_router.post("/me/availability")
def me_availability_add(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    weekdays: Annotated[list[int], Form()],
    start_time: FormStr,
    end_time: FormStr,
    kind: FormStr = "unavailable",
    note: FormOptStr = None,
) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        for weekday in weekdays:
            people.add_availability(
                db,
                user.employee,
                weekday=weekday,
                start_time=parse_time(start_time, "Start"),
                end_time=parse_time(end_time, "End"),
                kind=AvailabilityKind(kind),
                note=note,
            )
        return f"Saved for {len(weekdays)} weekday(s)"

    return guarded(request, db, "/me/availability", work)


@web_router.post("/me/availability/{rule_id}/delete")
def me_availability_delete(
    request: Request, db: DbSession, user: CurrentUser, rule_id: int
) -> Response:
    def work() -> str:
        rule = db.get(AvailabilityRule, rule_id)
        if rule is None or user.employee is None or rule.employee_id != user.employee.id:
            raise NotFoundError("Rule not found")
        people.remove_availability(db, rule)
        return "Rule removed"

    return guarded(request, db, "/me/availability", work)


@web_router.get("/calendar/{token}.ics")
def calendar_feed(db: DbSession, token: str) -> Response:
    employee = db.scalar(select(Employee).where(Employee.calendar_token == token))
    if employee is None:
        raise NotFoundError("Calendar not found")
    body = ical.feed(db, employee)
    return PlainTextResponse(body, media_type="text/calendar; charset=utf-8")


@web_router.get("/me/pay", response_class=HTMLResponse)
def me_pay(request: Request, db: DbSession, user: CurrentUser) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    period = payroll.current_period(db)
    estimate = payroll.calculate_payslip(db, employee, period)
    db.commit()
    return render(
        request,
        "me_pay.html",
        db=db,
        user=user,
        title="My pay",
        employee=employee,
        period=period,
        estimate=estimate,
        payslips=payroll.payslips_for_employee(db, employee.id),
        vacation=people.vacation_balance(
            db, employee, payroll.payroll_rules(db).vacation_days_per_year, today()
        ),
    )


@web_router.get("/me/pay/{payslip_id}.pdf")
def me_payslip_pdf(request: Request, db: DbSession, user: CurrentUser, payslip_id: int) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    slip = db.get(Payslip, payslip_id)
    if slip is None or slip.employee_id != employee.id:
        raise NotFoundError("Payslip not found")
    content = payslips.payslip_pdf(slip, company.get_company(db))
    return _pdf_response(content, payslips.payslip_filename(slip))


@web_router.get("/me/pay/{payslip_id}", response_class=HTMLResponse)
def me_payslip(request: Request, db: DbSession, user: CurrentUser, payslip_id: int) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    slip = db.get(Payslip, payslip_id)
    if slip is None or slip.employee_id != employee.id:
        raise NotFoundError("Payslip not found")
    return _render_payslip(request, db, user, slip)


@web_router.get("/me/time", response_class=HTMLResponse)
def me_time(request: Request, db: DbSession, user: CurrentUser) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    now = utcnow()
    entries = time_tracking.entries_in_window(
        db, now - timedelta(days=45), now + timedelta(days=1), employee_id=employee.id
    )
    recent_shifts = scheduling.list_shifts(
        db,
        now - timedelta(days=14),
        now,
        employee_id=employee.id,
        statuses=(ShiftStatus.PUBLISHED,),
    )
    return render(
        request,
        "me_time.html",
        db=db,
        user=user,
        title="My time",
        employee=employee,
        entries=list(reversed(entries)),
        recent_shifts=recent_shifts,
        open_entry=time_tracking.open_entry(db, employee.id),
    )


@web_router.post("/me/time/entries")
def me_time_entry(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    clock_in: FormStr,
    clock_out: FormStr,
    break_minutes: FormInt = 0,
    shift_id: FormOptStr = None,
    note: FormOptStr = None,
) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        shift = scheduling.get_shift(db, int(shift_id)) if shift_id else None
        entry = time_tracking.record_entry(
            db,
            user.employee,
            parse_datetime(clock_in, "Clock in"),
            parse_datetime(clock_out, "Clock out"),
            break_minutes=break_minutes,
            shift=shift,
            note=(note or "").strip() or None,
        )
        return f"Submitted {entry.worked_hours:.2f} h for approval"

    return guarded(request, db, "/me/time", work)


@web_router.get("/me/requests", response_class=HTMLResponse)
def me_requests(request: Request, db: DbSession, user: CurrentUser) -> Response:
    employee = _employee_or_notice(request, db, user)
    if isinstance(employee, Response):
        return employee
    return render(
        request,
        "me_requests.html",
        db=db,
        user=user,
        title="Time off",
        employee=employee,
        requests=people.list_time_off(db, employee_id=employee.id),
        kinds=TimeOffKind.choices(),
    )


@web_router.post("/me/requests")
def me_request_create(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    kind: FormStr,
    start_date: FormStr,
    end_date: FormStr,
    reason: FormOptStr = None,
) -> Response:
    def work() -> str:
        if user.employee is None:
            raise AuthenticationError("No employee record")
        people.request_time_off(
            db,
            user.employee,
            kind=TimeOffKind(kind),
            start_date=parse_date(start_date, "Start"),
            end_date=parse_date(end_date, "End"),
            reason=(reason or "").strip() or None,
        )
        return "Request sent to your manager"

    return guarded(request, db, "/me/requests", work)


# --- notifications --------------------------------------------------------------------------------


@web_router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request, db: DbSession, user: CurrentUser) -> Response:
    items = notifications.list_for_user(db, user)
    return render(
        request, "notifications.html", db=db, user=user, title="Notifications", items=items
    )


@web_router.post("/notifications/preferences")
def notifications_preferences(
    request: Request, db: DbSession, user: CurrentUser, email_notifications: FormOptStr = None
) -> Response:
    user.email_notifications = email_notifications == "1"
    db.commit()
    flash(request, "Preferences saved")
    return redirect("/notifications")


@web_router.post("/notifications/read-all")
def notifications_read_all(request: Request, db: DbSession, user: CurrentUser) -> Response:
    notifications.mark_all_read(db, user)
    db.commit()
    return redirect("/notifications")


__all__ = ["TimeEntry", "TimeEntryStatus", "render_error", "web_router"]

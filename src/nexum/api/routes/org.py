from __future__ import annotations

from fastapi import APIRouter

from nexum.api.deps import AdminUser, CurrentUser, DbSession, ManagerUser
from nexum.api.schemas import DepartmentIn, DepartmentOut, DepartmentPatch
from nexum.services import people
from nexum.services.events import commit_and_dispatch

router = APIRouter(prefix="/departments", tags=["org"])


@router.get("", response_model=list[DepartmentOut])
def list_departments(db: DbSession, _: CurrentUser) -> list[DepartmentOut]:
    return [DepartmentOut.model_validate(d) for d in people.list_departments(db)]


@router.post("", response_model=DepartmentOut, status_code=201)
def create_department(payload: DepartmentIn, db: DbSession, user: ManagerUser) -> DepartmentOut:
    department = people.create_department(db, payload.name, payload.cost_center, actor=user)
    commit_and_dispatch(db)
    return DepartmentOut.model_validate(department)


@router.patch("/{department_id}", response_model=DepartmentOut)
def patch_department(
    department_id: int, payload: DepartmentPatch, db: DbSession, user: AdminUser
) -> DepartmentOut:
    department = people.get_department(db, department_id)
    people.update_department(
        db,
        department,
        actor=user,
        name=payload.name,
        cost_center=payload.cost_center,
        monthly_budget=payload.monthly_budget,
        clear_budget=payload.clear_budget,
    )
    commit_and_dispatch(db)
    return DepartmentOut.model_validate(department)

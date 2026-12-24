from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import Staff
from schemas import StaffCreate, StaffRead, StaffUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/staff", tags=["staff"])


@router.get("", response_model=list[StaffRead])
def list_staff(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, Staff, request, limit, offset)


@router.get("/{staff_id}", response_model=StaffRead)
def get_staff_member(staff_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, Staff, (staff_id,))


@router.post("", response_model=StaffRead, status_code=201)
def create_staff_member(data: StaffCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, Staff, data.model_dump(exclude_unset=True))


@router.put("/{staff_id}", response_model=StaffRead)
def update_staff_member(
    staff_id: int, data: StaffUpdate, db: Session = Depends(get_hotel_db)
):
    return update_record(
        db, Staff, (staff_id,), data.model_dump(exclude_unset=True)
    )


@router.delete("/{staff_id}", status_code=204)
def delete_staff_member(staff_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, Staff, (staff_id,))
    return Response(status_code=204)

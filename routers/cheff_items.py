from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import CheffItem
from schemas import CheffItemCreate, CheffItemRead, CheffItemUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/cheff_items", tags=["cheff_items"])


@router.get("", response_model=list[CheffItemRead])
def list_cheff_items(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, CheffItem, request, limit, offset)


@router.get("/{staff_id}/{menu_id}", response_model=CheffItemRead)
def get_cheff_item(
    staff_id: int, menu_id: int, db: Session = Depends(get_hotel_db)
):
    return get_record(db, CheffItem, (staff_id, menu_id))


@router.post("", response_model=CheffItemRead, status_code=201)
def create_cheff_item(data: CheffItemCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, CheffItem, data.model_dump(exclude_unset=True))


@router.put("/{staff_id}/{menu_id}", response_model=CheffItemRead)
def update_cheff_item(
    staff_id: int,
    menu_id: int,
    data: CheffItemUpdate,
    db: Session = Depends(get_hotel_db),
):
    return update_record(
        db, CheffItem, (staff_id, menu_id), data.model_dump(exclude_unset=True)
    )


@router.delete("/{staff_id}/{menu_id}", status_code=204)
def delete_cheff_item(
    staff_id: int, menu_id: int, db: Session = Depends(get_hotel_db)
) -> Response:
    delete_record(db, CheffItem, (staff_id, menu_id))
    return Response(status_code=204)

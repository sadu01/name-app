from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import MenuItem
from schemas import MenuCreate, MenuRead, MenuUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/menu", tags=["menu"])


@router.get("", response_model=list[MenuRead])
def list_menu(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, MenuItem, request, limit, offset)


@router.get("/{menu_id}", response_model=MenuRead)
def get_menu_item(menu_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, MenuItem, (menu_id,))


@router.post("", response_model=MenuRead, status_code=201)
def create_menu_item(data: MenuCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, MenuItem, data.model_dump(exclude_unset=True))


@router.put("/{menu_id}", response_model=MenuRead)
def update_menu_item(
    menu_id: int, data: MenuUpdate, db: Session = Depends(get_hotel_db)
):
    return update_record(
        db, MenuItem, (menu_id,), data.model_dump(exclude_unset=True)
    )


@router.delete("/{menu_id}", status_code=204)
def delete_menu_item(menu_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, MenuItem, (menu_id,))
    return Response(status_code=204)

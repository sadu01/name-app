from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import RestaurantTable
from schemas import TableCreate, TableRead, TableUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/tables", tags=["tables"])


@router.get("", response_model=list[TableRead])
def list_tables(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, RestaurantTable, request, limit, offset)


@router.get("/{table_id}", response_model=TableRead)
def get_table(table_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, RestaurantTable, (table_id,))


@router.post("", response_model=TableRead, status_code=201)
def create_table(data: TableCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, RestaurantTable, data.model_dump(exclude_unset=True))


@router.put("/{table_id}", response_model=TableRead)
def update_table(
    table_id: int, data: TableUpdate, db: Session = Depends(get_hotel_db)
):
    return update_record(
        db, RestaurantTable, (table_id,), data.model_dump(exclude_unset=True)
    )


@router.delete("/{table_id}", status_code=204)
def delete_table(table_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, RestaurantTable, (table_id,))
    return Response(status_code=204)

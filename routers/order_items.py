from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import OrderItem
from schemas import OrderItemCreate, OrderItemRead, OrderItemUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/order_items", tags=["order_items"])


@router.get("", response_model=list[OrderItemRead])
def list_order_items(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, OrderItem, request, limit, offset)


@router.get("/{order_id}/{menu_id}", response_model=OrderItemRead)
def get_order_item(order_id: int, menu_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, OrderItem, (order_id, menu_id))


@router.post("", response_model=OrderItemRead, status_code=201)
def create_order_item(data: OrderItemCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, OrderItem, data.model_dump(exclude_unset=True))


@router.put("/{order_id}/{menu_id}", response_model=OrderItemRead)
def update_order_item(
    order_id: int,
    menu_id: int,
    data: OrderItemUpdate,
    db: Session = Depends(get_hotel_db),
):
    return update_record(
        db, OrderItem, (order_id, menu_id), data.model_dump(exclude_unset=True)
    )


@router.delete("/{order_id}/{menu_id}", status_code=204)
def delete_order_item(
    order_id: int, menu_id: int, db: Session = Depends(get_hotel_db)
) -> Response:
    delete_record(db, OrderItem, (order_id, menu_id))
    return Response(status_code=204)

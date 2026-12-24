from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import Order
from schemas import OrderCreate, OrderRead, OrderUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.get("", response_model=list[OrderRead])
def list_orders(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, Order, request, limit, offset)


@router.get("/{order_id}", response_model=OrderRead)
def get_order(order_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, Order, (order_id,))


@router.post("", response_model=OrderRead, status_code=201)
def create_order(data: OrderCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, Order, data.model_dump(exclude_unset=True))


@router.put("/{order_id}", response_model=OrderRead)
def update_order(order_id: int, data: OrderUpdate, db: Session = Depends(get_hotel_db)):
    return update_record(
        db, Order, (order_id,), data.model_dump(exclude_unset=True)
    )


@router.delete("/{order_id}", status_code=204)
def delete_order(order_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, Order, (order_id,))
    return Response(status_code=204)

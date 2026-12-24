from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import Payment
from schemas import PaymentCreate, PaymentRead, PaymentUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/payments", tags=["payments"])


@router.get("", response_model=list[PaymentRead])
def list_payments(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, Payment, request, limit, offset)


@router.get("/{payment_id}", response_model=PaymentRead)
def get_payment(payment_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, Payment, (payment_id,))


@router.post("", response_model=PaymentRead, status_code=201)
def create_payment(data: PaymentCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, Payment, data.model_dump(exclude_unset=True))


@router.put("/{payment_id}", response_model=PaymentRead)
def update_payment(
    payment_id: int, data: PaymentUpdate, db: Session = Depends(get_hotel_db)
):
    return update_record(
        db, Payment, (payment_id,), data.model_dump(exclude_unset=True)
    )


@router.delete("/{payment_id}", status_code=204)
def delete_payment(payment_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, Payment, (payment_id,))
    return Response(status_code=204)

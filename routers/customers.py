from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import Customer
from schemas import CustomerCreate, CustomerRead, CustomerUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/customers", tags=["customers"])


@router.get("", response_model=list[CustomerRead])
def list_customers(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, Customer, request, limit, offset)


@router.get("/{customer_id}", response_model=CustomerRead)
def get_customer(customer_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, Customer, (customer_id,))


@router.post("", response_model=CustomerRead, status_code=201)
def create_customer(data: CustomerCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, Customer, data.model_dump(exclude_unset=True))


@router.put("/{customer_id}", response_model=CustomerRead)
def update_customer(
    customer_id: int, data: CustomerUpdate, db: Session = Depends(get_hotel_db)
):
    return update_record(
        db, Customer, (customer_id,), data.model_dump(exclude_unset=True)
    )


@router.delete("/{customer_id}", status_code=204)
def delete_customer(customer_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, Customer, (customer_id,))
    return Response(status_code=204)

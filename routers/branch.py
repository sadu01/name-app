from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.orm import Session

from hotel_database import get_hotel_db
from models import Branch
from schemas import BranchCreate, BranchRead, BranchUpdate
from routers.common import create_record, delete_record, get_record, list_records, update_record

router = APIRouter(prefix="/api/branch", tags=["branch"])


@router.get("", response_model=list[BranchRead])
def list_branch(
    request: Request,
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_hotel_db),
):
    return list_records(db, Branch, request, limit, offset)


@router.get("/{branch_id}", response_model=BranchRead)
def get_branch(branch_id: int, db: Session = Depends(get_hotel_db)):
    return get_record(db, Branch, (branch_id,))


@router.post("", response_model=BranchRead, status_code=201)
def create_branch(data: BranchCreate, db: Session = Depends(get_hotel_db)):
    return create_record(db, Branch, data.model_dump(exclude_unset=True))


@router.put("/{branch_id}", response_model=BranchRead)
def update_branch(
    branch_id: int, data: BranchUpdate, db: Session = Depends(get_hotel_db)
):
    return update_record(db, Branch, (branch_id,), data.model_dump(exclude_unset=True))


@router.delete("/{branch_id}", status_code=204)
def delete_branch(branch_id: int, db: Session = Depends(get_hotel_db)) -> Response:
    delete_record(db, Branch, (branch_id,))
    return Response(status_code=204)

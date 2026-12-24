import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import DateTime, Enum, Integer, Numeric, String
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


def list_records(
    db: Session,
    model: type,
    request: Request,
    limit: int,
    offset: int,
) -> list[Any]:
    try:
        columns = {column.key: column for column in model.__table__.columns}
        query = db.query(model)
        seen_filters: set[str] = set()

        for name, value in request.query_params.multi_items():
            if name in {"limit", "offset"}:
                continue
            if name not in columns:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown filter column: {name}",
                )
            if name in seen_filters:
                raise HTTPException(
                    status_code=422,
                    detail=f"Filter may only be specified once: {name}",
                )
            seen_filters.add(name)
            column = columns[name]
            try:
                parsed_value = _parse_filter(column.type, value)
            except (ValueError, InvalidOperation) as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid filter value for {name}",
                ) from exc
            query = query.filter(column == parsed_value)

        return (
            query.order_by(*model.__mapper__.primary_key)
            .offset(offset)
            .limit(limit)
            .all()
        )
    except SQLAlchemyError as exc:
        _log_database_failure(exc)
        raise HTTPException(status_code=500, detail="Database operation failed") from exc


def get_record(db: Session, model: type, key_values: tuple[int, ...]) -> Any:
    identity: Any = key_values[0] if len(key_values) == 1 else key_values
    try:
        record = db.get(model, identity)
    except SQLAlchemyError as exc:
        _log_database_failure(exc)
        raise HTTPException(status_code=500, detail="Database operation failed") from exc
    if record is None:
        raise HTTPException(status_code=404, detail="Record not found")
    return record


def create_record(db: Session, model: type, values: dict[str, Any]) -> Any:
    record = model(**values)
    db.add(record)
    _commit(db)
    try:
        db.refresh(record)
    except SQLAlchemyError as exc:
        db.rollback()
        _log_database_failure(exc)
        raise HTTPException(status_code=500, detail="Database operation failed") from exc
    return record


def update_record(
    db: Session,
    model: type,
    key_values: tuple[int, ...],
    values: dict[str, Any],
) -> Any:
    record = get_record(db, model, key_values)
    for field, value in values.items():
        setattr(record, field, value)
    _commit(db)
    try:
        db.refresh(record)
    except SQLAlchemyError as exc:
        db.rollback()
        _log_database_failure(exc)
        raise HTTPException(status_code=500, detail="Database operation failed") from exc
    return record


def delete_record(db: Session, model: type, key_values: tuple[int, ...]) -> None:
    record = get_record(db, model, key_values)
    db.delete(record)
    _commit(db)


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="The change conflicts with existing data or related records",
        ) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        _log_database_failure(exc)
        raise HTTPException(status_code=500, detail="Database operation failed") from exc


def _log_database_failure(exc: SQLAlchemyError) -> None:
    logger.error("Hotel database operation failed (%s)", type(exc).__name__)


def _parse_filter(column_type: Any, value: str) -> Any:
    if isinstance(column_type, Integer):
        return int(value)
    if isinstance(column_type, Numeric):
        return Decimal(value)
    if isinstance(column_type, DateTime):
        return datetime.fromisoformat(value)
    if isinstance(column_type, Enum):
        if value not in column_type.enums:
            raise ValueError("Invalid enum value")
        return value
    if isinstance(column_type, String):
        if column_type.length is not None and len(value) > column_type.length:
            raise ValueError("Filter exceeds the column length")
        return value
    raise ValueError("Unsupported filter type")

import os
from typing import Optional

from dotenv import load_dotenv
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

load_dotenv()

_database_url = os.getenv("HOTEL_DATABASE_URL")
SessionLocal: Optional[sessionmaker[Session]] = None

if _database_url:
    _url = make_url(_database_url)
    if _url.drivername in {"postgres", "postgresql", "postgresql+psycopg2"}:
        _url = _url.set(drivername="postgresql+psycopg")
    _engine = create_engine(_url, pool_pre_ping=True)
    SessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=_engine,
    )


def get_hotel_db():
    if SessionLocal is None:
        raise HTTPException(
            status_code=503,
            detail="Hotel database is not configured",
        )

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

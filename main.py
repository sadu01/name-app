import logging
import os

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from auth import require_hotel_api_access
from hotel_database import get_hotel_db
from routers import (
    branch,
    cheff_items,
    customers,
    menu,
    order_items,
    orders,
    payments,
    staff,
    tables,
    auth as auth_router,
)


logger = logging.getLogger(__name__)


def _allowed_origins() -> list[str]:
    local_origins = [
        "http://localhost:5500",
        "http://127.0.0.1:5500",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]
    configured = os.getenv("FRONTEND_ORIGINS")
    if not configured:
        return local_origins

    configured_origins = [
        origin.strip().rstrip("/")
        for origin in configured.split(",")
        if origin.strip()
    ]
    if "*" in configured_origins:
        raise RuntimeError("FRONTEND_ORIGINS must not contain a wildcard")
    return list(dict.fromkeys([*local_origins, *configured_origins]))


app = FastAPI(
    title="Hotel Management API",
    description="API for managing hotel operations",
    version="1.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)
app.include_router(auth_router.router)
for hotel_router in (
    branch.router,
    cheff_items.router,
    customers.router,
    menu.router,
    order_items.router,
    orders.router,
    payments.router,
    staff.router,
    tables.router,
):
    app.include_router(
        hotel_router,
        dependencies=[Depends(require_hotel_api_access)],
    )


@app.exception_handler(RequestValidationError)
async def sanitized_validation_error(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    del _request
    errors = [
        {
            "loc": error.get("loc", ()),
            "msg": error.get("msg", "Invalid input"),
            "type": error.get("type", "value_error"),
        }
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(SQLAlchemyError)
async def database_error(
    _request: Request, exc: SQLAlchemyError
) -> JSONResponse:
    logger.error(
        "Database operation failed",
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return JSONResponse(
        status_code=503,
        content={"detail": "Database operation failed"},
    )


@app.get("/")
def home() -> dict:
    return {"message": "API"}


@app.get("/api/health/database")
def hotel_db_check(db: Session = Depends(get_hotel_db)) -> dict:
    try:
        database_name = db.execute(text("SELECT current_database()")).scalar_one()
        return {"status": "connected", "database": database_name}
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Hotel database connection failed",
        ) from exc


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)

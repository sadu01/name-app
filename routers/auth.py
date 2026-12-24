from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from auth import (
    ACCESS_TOKEN_MINUTES,
    create_access_token,
    get_current_user,
    hash_password,
    login_rate_limiter,
    verify_password,
)
from auth_schemas import AccountRead, LoginRequest, LoginResponse
from hotel_database import get_hotel_db
from models import HotelUser

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=LoginResponse)
def login(
    data: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_hotel_db),
) -> LoginResponse:
    rate_key = request.client.host if request.client else "unknown"
    login_rate_limiter.check(rate_key)

    account = (
        db.query(HotelUser)
        .filter(HotelUser.email == str(data.email).strip().lower())
        .first()
    )
    if (
        account is None
        or not account.is_active
        or not verify_password(data.password, account.password_hash)
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    login_rate_limiter.reset(rate_key)
    response.headers["Cache-Control"] = "no-store"
    return LoginResponse(
        access_token=create_access_token(account.id),
        expires_in=ACCESS_TOKEN_MINUTES * 60,
        account=AccountRead.model_validate(account),
    )


@router.get("/me", response_model=AccountRead)
def get_me(
    response: Response,
    account: HotelUser = Depends(get_current_user),
) -> AccountRead:
    response.headers["Cache-Control"] = "no-store"
    return AccountRead.model_validate(account)

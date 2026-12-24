from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StrictStr


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: Annotated[StrictStr, Field(min_length=12, max_length=256)]


class AccountRead(BaseModel):
    id: int
    name: str
    email: EmailStr
    role: Literal["owner", "user"]

    model_config = ConfigDict(from_attributes=True)


class LoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    account: AccountRead

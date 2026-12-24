from datetime import datetime
from decimal import Decimal
from typing import Annotated, ClassVar, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

Int32 = Annotated[
    StrictInt,
    Field(ge=-2147483648, le=2147483647),
]
String200 = Annotated[StrictStr, Field(max_length=200)]
String300 = Annotated[StrictStr, Field(max_length=300)]
String500 = Annotated[StrictStr, Field(max_length=500)]
String1000 = Annotated[StrictStr, Field(max_length=1000)]
Money = Annotated[Decimal, Field(max_digits=10, decimal_places=2)]
OrderStatus = Literal["preparing", "ready", "cancelled", "completed"]
PaymentStatus = Literal["pending", "completed", "cancelled"]
StaffRole = Literal["cheff", "waiter", "cashier", "manager"]


class SchemaBase(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class UpdateSchema(SchemaBase):
    non_nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def reject_null_for_required_columns(cls, value):
        if isinstance(value, dict):
            null_fields = sorted(
                field
                for field in cls.non_nullable_fields
                if field in value and value[field] is None
            )
            if null_fields:
                raise ValueError(
                    f"These fields cannot be null: {', '.join(null_fields)}"
                )
        return value


class BranchCreate(SchemaBase):
    branch_id: Int32
    branch_name: String200
    branch_address: String1000
    branch_number: Int32


class BranchUpdate(UpdateSchema):
    non_nullable_fields = frozenset(
        {"branch_name", "branch_address", "branch_number"}
    )

    branch_name: Optional[String200] = None
    branch_address: Optional[String1000] = None
    branch_number: Optional[Int32] = None


class BranchRead(SchemaBase):
    branch_id: Int32
    branch_name: String200
    branch_address: String1000
    branch_number: Int32


class CheffItemCreate(SchemaBase):
    staff_id: Int32
    menu_id: Int32


class CheffItemUpdate(UpdateSchema):
    pass


class CheffItemRead(SchemaBase):
    staff_id: Int32
    menu_id: Int32


class CustomerCreate(SchemaBase):
    customer_name: Optional[String200] = None


class CustomerUpdate(UpdateSchema):
    customer_name: Optional[String200] = None


class CustomerRead(SchemaBase):
    customer_id: Int32
    customer_name: Optional[String200]


class MenuCreate(SchemaBase):
    name_of_the_item: Optional[String500] = None
    price: Optional[Int32] = None
    category: Optional[String500] = None


class MenuUpdate(UpdateSchema):
    name_of_the_item: Optional[String500] = None
    price: Optional[Int32] = None
    category: Optional[String500] = None


class MenuRead(SchemaBase):
    menu_id: Int32
    name_of_the_item: Optional[String500]
    price: Optional[Int32]
    category: Optional[String500]


class OrderItemCreate(SchemaBase):
    order_id: Int32
    menu_id: Int32
    quantity: Int32 = 1
    menu_price: Int32
    total_price: Optional[Money] = None


class OrderItemUpdate(UpdateSchema):
    non_nullable_fields = frozenset({"quantity", "menu_price"})

    quantity: Optional[Int32] = None
    menu_price: Optional[Int32] = None
    total_price: Optional[Money] = None


class OrderItemRead(SchemaBase):
    order_id: Int32
    menu_id: Int32
    quantity: Int32
    menu_price: Int32
    total_price: Optional[Money]


class OrderCreate(SchemaBase):
    customer_id: Optional[Int32] = None
    order_date: Optional[datetime] = None
    order_taken: Optional[Int32] = None
    table_id: Int32
    order_status: Optional[OrderStatus] = None

    @field_validator("order_date")
    @classmethod
    def require_naive_order_date(cls, value):
        if value is not None and value.utcoffset() is not None:
            raise ValueError("order_date must not include a timezone")
        return value


class OrderUpdate(UpdateSchema):
    non_nullable_fields = frozenset({"table_id"})

    customer_id: Optional[Int32] = None
    order_date: Optional[datetime] = None
    order_taken: Optional[Int32] = None
    table_id: Optional[Int32] = None
    order_status: Optional[OrderStatus] = None

    @field_validator("order_date")
    @classmethod
    def require_naive_order_date(cls, value):
        if value is not None and value.utcoffset() is not None:
            raise ValueError("order_date must not include a timezone")
        return value


class OrderRead(SchemaBase):
    order_id: Int32
    customer_id: Optional[Int32]
    order_date: Optional[datetime]
    order_taken: Optional[Int32]
    table_id: Int32
    order_status: Optional[OrderStatus]


class PaymentCreate(SchemaBase):
    order_id: Optional[Int32] = None
    total_amount: Optional[Money] = None
    payment_method: Annotated[StrictStr, Field(max_length=300)]
    payment_status: Optional[PaymentStatus] = None


class PaymentUpdate(UpdateSchema):
    non_nullable_fields = frozenset({"payment_method"})

    order_id: Optional[Int32] = None
    total_amount: Optional[Money] = None
    payment_method: Optional[String300] = None
    payment_status: Optional[PaymentStatus] = None


class PaymentRead(SchemaBase):
    payment_id: Int32
    order_id: Optional[Int32]
    total_amount: Optional[Money]
    payment_method: String300
    payment_status: Optional[PaymentStatus]


class StaffCreate(SchemaBase):
    staff_name: Optional[String200] = None
    staff_role: Optional[StaffRole] = None
    staff_salary: Int32
    staff_branch: Int32


class StaffUpdate(UpdateSchema):
    non_nullable_fields = frozenset({"staff_salary", "staff_branch"})

    staff_name: Optional[String200] = None
    staff_role: Optional[StaffRole] = None
    staff_salary: Optional[Int32] = None
    staff_branch: Optional[Int32] = None


class StaffRead(SchemaBase):
    staff_id: Int32
    staff_name: Optional[String200]
    staff_role: Optional[StaffRole]
    staff_salary: Int32
    staff_branch: Int32


class TableCreate(SchemaBase):
    table_number: Int32
    table_capacity: Int32
    branch_id: Optional[Int32] = None


class TableUpdate(UpdateSchema):
    non_nullable_fields = frozenset({"table_number", "table_capacity"})

    table_number: Optional[Int32] = None
    table_capacity: Optional[Int32] = None
    branch_id: Optional[Int32] = None


class TableRead(SchemaBase):
    table_id: Int32
    table_number: Int32
    table_capacity: Int32
    branch_id: Optional[Int32]

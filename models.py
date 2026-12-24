from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class HotelBase(DeclarativeBase):
    pass


class HotelUser(HotelBase):
    __tablename__ = "hotel_users"
    __table_args__ = (
        CheckConstraint("role IN ('owner', 'user')", name="ck_hotel_users_role"),
        Index("uq_hotel_users_email", "email", unique=True),
        Index(
            "uq_hotel_users_single_owner",
            "role",
            unique=True,
            postgresql_where=text("role = 'owner'"),
            sqlite_where=text("role = 'owner'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="user", server_default="user"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Branch(HotelBase):
    __tablename__ = "branch"

    branch_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    branch_name: Mapped[str] = mapped_column(String(200), nullable=False)
    branch_address: Mapped[str] = mapped_column(String(1000), nullable=False)
    branch_number: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)


class CheffItem(HotelBase):
    __tablename__ = "cheff_items"

    staff_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("staff.staff_id"), primary_key=True
    )
    menu_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("menu.menu_id"), primary_key=True
    )


class Customer(HotelBase):
    __tablename__ = "customers"

    customer_id: Mapped[int] = mapped_column(
        Integer, Identity(always=True), primary_key=True
    )
    customer_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)


class MenuItem(HotelBase):
    __tablename__ = "menu"

    menu_id: Mapped[int] = mapped_column(
        Integer, Identity(always=True), primary_key=True
    )
    name_of_the_item: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    price: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    category: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)


class OrderItem(HotelBase):
    __tablename__ = "order_items"

    order_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("orders.order_id"), primary_key=True
    )
    menu_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("menu.menu_id"), primary_key=True
    )
    quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    menu_price: Mapped[int] = mapped_column(Integer, nullable=False)
    total_price: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(10, 2), nullable=True
    )


class Order(HotelBase):
    __tablename__ = "orders"

    order_id: Mapped[int] = mapped_column(
        Integer, Identity(always=True), primary_key=True
    )
    customer_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("customers.customer_id"), nullable=True
    )
    order_date: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=False), nullable=True, server_default=text("CURRENT_TIMESTAMP")
    )
    order_taken: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("staff.staff_id"), nullable=True
    )
    table_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tables.table_id"), nullable=False, unique=True
    )
    order_status: Mapped[Optional[str]] = mapped_column(
        Enum(
            "preparing",
            "ready",
            "cancelled",
            "completed",
            name="order_status",
            native_enum=True,
            create_constraint=False,
        ),
        nullable=True,
    )


class Payment(HotelBase):
    __tablename__ = "payments"

    payment_id: Mapped[int] = mapped_column(
        Integer, Identity(always=True), primary_key=True
    )
    order_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("orders.order_id"), nullable=True
    )
    total_amount: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(10, 2), nullable=True
    )
    payment_method: Mapped[str] = mapped_column(String(300), nullable=False)
    payment_status: Mapped[Optional[str]] = mapped_column(
        Enum(
            "pending",
            "completed",
            "cancelled",
            name="payment_status",
            native_enum=True,
            create_constraint=False,
        ),
        nullable=True,
    )


class Staff(HotelBase):
    __tablename__ = "staff"

    staff_id: Mapped[int] = mapped_column(
        Integer, Identity(always=True), primary_key=True
    )
    staff_name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    staff_role: Mapped[Optional[str]] = mapped_column(
        Enum(
            "cheff",
            "waiter",
            "cashier",
            "manager",
            name="staff_role_enum",
            native_enum=True,
            create_constraint=False,
        ),
        nullable=True,
    )
    staff_salary: Mapped[int] = mapped_column(Integer, nullable=False)
    staff_branch: Mapped[int] = mapped_column(
        Integer, ForeignKey("branch.branch_id"), nullable=False
    )


class RestaurantTable(HotelBase):
    __tablename__ = "tables"

    table_id: Mapped[int] = mapped_column(
        Integer, Identity(always=True), primary_key=True
    )
    table_number: Mapped[int] = mapped_column(
        Integer, nullable=False, unique=True
    )
    table_capacity: Mapped[int] = mapped_column(Integer, nullable=False)
    branch_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("branch.branch_id"), nullable=True
    )

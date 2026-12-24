"""Create hotel API accounts.

Revision ID: 0001_hotel_users
Revises:
"""

from alembic import op
import sqlalchemy as sa

revision = "0001_hotel_users"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hotel_users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column(
            "role",
            sa.String(length=20),
            server_default="user",
            nullable=False,
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.true(),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('owner', 'user')",
            name="ck_hotel_users_role",
        ),
    )
    op.create_index("uq_hotel_users_email", "hotel_users", ["email"], unique=True)
    op.create_index(
        "uq_hotel_users_single_owner",
        "hotel_users",
        ["role"],
        unique=True,
        postgresql_where=sa.text("role = 'owner'"),
        sqlite_where=sa.text("role = 'owner'"),
    )


def downgrade() -> None:
    op.drop_index("uq_hotel_users_single_owner", table_name="hotel_users")
    op.drop_index("uq_hotel_users_email", table_name="hotel_users")
    op.drop_table("hotel_users")

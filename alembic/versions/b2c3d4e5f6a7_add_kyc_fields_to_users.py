"""add kyc fields to users

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-10-16

Adds three columns to the users table for identity verification state:
  kyc_status      — current KYC status (not_started | pending | approved | declined)
  kyc_session_id  — Didit session reference; never stores raw ID data
  kyc_verified_at — timestamp of successful verification
"""

from alembic import op
import sqlalchemy as sa

revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("kyc_status", sa.String(50), nullable=False, server_default="not_started"),
    )
    op.add_column(
        "users",
        sa.Column("kyc_session_id", sa.String(255), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("kyc_verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_users_kyc_status", "users", ["kyc_status"])
    op.create_index("ix_users_kyc_session_id", "users", ["kyc_session_id"])


def downgrade() -> None:
    op.drop_index("ix_users_kyc_session_id", table_name="users")
    op.drop_index("ix_users_kyc_status", table_name="users")
    op.drop_column("users", "kyc_verified_at")
    op.drop_column("users", "kyc_session_id")
    op.drop_column("users", "kyc_status")

"""Separate user registration from the notification subscription.

Notifications can be disabled when Telegram reports that the bot can no longer
reach a chat. The user row is kept so that a later /start can re-enable
notifications without losing the registration.

Revision ID: 20261130_03_user_notifications
Revises: 20261120_02_event_snapshot_hash
"""

import sqlalchemy as sa
from alembic import op

revision = "20261130_03_user_notifications"
down_revision = "20261120_02_event_snapshot_hash"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "notifications_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "users",
        sa.Column("notifications_disabled_reason", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("notifications_disabled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "created_at")
    op.drop_column("users", "notifications_disabled_at")
    op.drop_column("users", "notifications_disabled_reason")
    op.drop_column("users", "notifications_enabled")

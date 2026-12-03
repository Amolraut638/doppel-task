"""Add category, escalation, period, snooze_count, and unique active label index

Revision ID: 0002_escalation_limits
Revises: 0001_initial
Create Date: 2026-12-03 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_escalation_limits"
down_revision: str | Sequence[str] | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "reminders",
        sa.Column("category", sa.String(length=20), server_default="BILL", nullable=False),
    )
    op.add_column(
        "reminders",
        sa.Column("escalate", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )
    op.create_index(
        "uq_reminders_user_title_category_active",
        "reminders",
        ["user_id", "title", "category"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.add_column(
        "reminder_occurrences",
        sa.Column("period", sa.String(length=7), server_default="1970-01", nullable=False),
    )
    op.execute("UPDATE reminder_occurrences SET period = to_char(due_date, 'YYYY-MM')")
    op.alter_column("reminder_occurrences", "period", server_default=None)

    op.add_column(
        "reminder_occurrences",
        sa.Column("escalation_stage", sa.String(length=20), server_default="due_day", nullable=False),
    )
    op.add_column(
        "reminder_occurrences",
        sa.Column("overdue_nudges_sent", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "reminder_occurrences",
        sa.Column("snooze_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_index(
        "ix_occurrences_user_period",
        "reminder_occurrences",
        ["user_id", "period", "due_date"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_occurrences_user_period", table_name="reminder_occurrences")
    op.drop_column("reminder_occurrences", "snooze_count")
    op.drop_column("reminder_occurrences", "overdue_nudges_sent")
    op.drop_column("reminder_occurrences", "escalation_stage")
    op.drop_column("reminder_occurrences", "period")

    op.drop_index("uq_reminders_user_title_category_active", table_name="reminders")
    op.drop_column("reminders", "escalate")
    op.drop_column("reminders", "category")

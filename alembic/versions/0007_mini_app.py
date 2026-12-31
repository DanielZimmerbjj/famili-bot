"""Persist a household plan, cycle limit and idempotent conversations."""

import sqlalchemy as sa

from alembic import op
from family_bot.models import ConversationTurn

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    for table, column in (
        ("households", sa.Column("spending_plan", sa.JSON(), nullable=True)),
        ("budget_cycles", sa.Column("spending_limit_kzt", sa.Numeric(24, 8), nullable=True)),
    ):
        if column.name not in {c["name"] for c in sa.inspect(bind).get_columns(table)}:
            op.add_column(table, column)
    ConversationTurn.__table__.create(bind, checkfirst=True)
    if "ix_ledger_reversal" not in {
        i["name"] for i in sa.inspect(bind).get_indexes("ledger_entries")
    }:
        op.create_index("ix_ledger_reversal", "ledger_entries", ["reversal_of_id"])


def downgrade() -> None:
    op.drop_index("ix_ledger_reversal", "ledger_entries")
    op.drop_table("conversation_turns")
    op.drop_column("budget_cycles", "spending_limit_kzt")
    op.drop_column("households", "spending_plan")

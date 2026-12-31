"""Keep Mini App upload metadata and the two sides of personal transfers."""

import sqlalchemy as sa

from alembic import op
from family_bot.models import BankTransfer

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "mini_upload" not in {c["name"] for c in sa.inspect(bind).get_columns("receipts")}:
        op.add_column("receipts", sa.Column("mini_upload", sa.JSON(), nullable=True))
    BankTransfer.__table__.create(bind, checkfirst=True)


def downgrade() -> None:
    op.drop_table("bank_transfers")
    op.drop_column("receipts", "mini_upload")

"""Keep authenticated Mini App launches valid across suspension and restarts."""

from alembic import op
from family_bot.models import MiniSession

revision = "0009_mini_sessions"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    MiniSession.__table__.create(op.get_bind(), checkfirst=True)


def downgrade() -> None:
    op.drop_table("mini_sessions")

"""Store personal review notes separately from recalculated holdings."""

from alembic import op

revision = "0013_pnl_review_notes"
down_revision = "0012_pnl_recognition"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS trading_pnl_review_notes (
            as_of DATE NOT NULL,
            security TEXT NOT NULL CHECK (security ~ '^[0-9]{6}[.](SH|SZ|BJ)$'),
            body TEXT NOT NULL CHECK (char_length(body) <= 1000),
            revision BIGINT NOT NULL CHECK (revision > 0),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (as_of, security)
        )
    """)


def downgrade() -> None:
    pass

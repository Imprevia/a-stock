"""Keep provisional company-action observations separate from ledger evidence."""

from alembic import op

revision = "0014_pnl_action_observations"
down_revision = "0013_pnl_review_notes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS trading_pnl_action_observations (
            as_of DATE NOT NULL,
            security TEXT NOT NULL CHECK (security ~ '^[0-9]{6}[.](SH|SZ|BJ)$'),
            data JSONB NOT NULL,
            PRIMARY KEY (as_of, security)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS trading_pnl_action_observations")

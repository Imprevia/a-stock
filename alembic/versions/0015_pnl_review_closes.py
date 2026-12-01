"""Store review close evidence and pending dated work separately from valuations."""

from alembic import op


revision = "0015_pnl_review_closes"
down_revision = "0014_pnl_action_observations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE trading_pnl_review_prices (
            as_of date NOT NULL,
            security text NOT NULL,
            close numeric,
            source text,
            reason text,
            retry_on date,
            PRIMARY KEY (as_of, security),
            CHECK ((close IS NOT NULL AND close > 0 AND source IS NOT NULL AND reason IS NULL AND retry_on IS NULL)
                OR (close IS NULL AND source IS NULL AND reason IS NOT NULL))
        )
    """)
    op.execute("""
        CREATE TABLE trading_pnl_review_work (
            as_of date PRIMARY KEY,
            retry_on date NOT NULL
        )
    """)
    op.execute("CREATE INDEX trading_pnl_review_work_due_idx ON trading_pnl_review_work(retry_on, as_of)")


def downgrade() -> None:
    op.drop_table("trading_pnl_review_work")
    op.drop_table("trading_pnl_review_prices")

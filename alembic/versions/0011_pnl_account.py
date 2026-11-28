"""Store explicitly confirmed cash and net external funding."""

from alembic import op

revision = "0011_pnl_account"
down_revision = "0010_pnl_calculation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE IF NOT EXISTS trading_pnl_funding (
        opening_date DATE NOT NULL,
        as_of DATE NOT NULL CHECK (as_of >= opening_date),
        amount NUMERIC(15, 2) NOT NULL CHECK (as_of > opening_date OR amount >= 0),
        PRIMARY KEY (opening_date, as_of)
    )""")
    op.execute("""CREATE TABLE IF NOT EXISTS trading_pnl_scheduled_runs (
        run_id TEXT PRIMARY KEY REFERENCES collection_runs(run_id),
        as_of DATE NOT NULL
    )""")
    op.execute("""CREATE INDEX IF NOT EXISTS trading_pnl_scheduled_runs_date
                  ON trading_pnl_scheduled_runs(as_of)""")


def downgrade() -> None:
    # Keep confirmed accounting data available on re-upgrade.
    pass

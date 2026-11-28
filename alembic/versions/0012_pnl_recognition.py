"""Remember the recognition version that assigned a screenshot's row numbers."""

from alembic import op

revision = "0012_pnl_recognition"
down_revision = "0011_pnl_account"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""ALTER TABLE trading_pnl_images
                  ADD COLUMN IF NOT EXISTS recognition_version INTEGER""")


def downgrade() -> None:
    # Preserve source row identity across an application rollback.
    pass

"""Checkpoint source refreshes within a catalogue event."""

from alembic import op

revision = "0027_catalogue_refresh_progress"
down_revision = "0026_catalogue_metadata_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE catalogue_change ADD COLUMN refresh_progress jsonb "
        "NOT NULL DEFAULT '{}'::jsonb"
    )


def downgrade() -> None:
    op.drop_column("catalogue_change", "refresh_progress")

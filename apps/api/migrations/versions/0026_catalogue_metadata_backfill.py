"""Retain deferred metadata backfill work in the catalogue queue."""

from alembic import op

revision = "0026_catalogue_metadata_backfill"
down_revision = "0025_catalogue_identity_changes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("catalogue_change_trigger_check", "catalogue_change", type_="check")
    op.create_check_constraint(
        "catalogue_change_trigger_check",
        "catalogue_change",
        "trigger IN ('new_work','quarter_exit','identity_change','metadata_backfill')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE catalogue_change SET trigger='new_work',event_key='metadata:'||event_key "
        "WHERE trigger='metadata_backfill'"
    )
    op.drop_constraint("catalogue_change_trigger_check", "catalogue_change", type_="check")
    op.create_check_constraint(
        "catalogue_change_trigger_check",
        "catalogue_change",
        "trigger IN ('new_work','quarter_exit','identity_change')",
    )

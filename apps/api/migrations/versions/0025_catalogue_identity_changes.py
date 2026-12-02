"""Enqueue display updates when established work identities change."""

from alembic import op

revision = "0025_catalogue_identity_changes"
down_revision = "0024_catalogue_changes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("catalogue_change_trigger_check", "catalogue_change", type_="check")
    op.create_check_constraint(
        "catalogue_change_trigger_check",
        "catalogue_change",
        "trigger IN ('new_work', 'quarter_exit', 'identity_change')",
    )


def downgrade() -> None:
    op.execute("UPDATE catalogue_change SET trigger='new_work' WHERE trigger='identity_change'")
    op.drop_constraint("catalogue_change_trigger_check", "catalogue_change", type_="check")
    op.create_check_constraint(
        "catalogue_change_trigger_check",
        "catalogue_change",
        "trigger IN ('new_work','quarter_exit')",
    )

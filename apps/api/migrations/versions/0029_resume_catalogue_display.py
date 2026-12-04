"""Resume catalogue display jobs closed by earlier validation failures."""

from alembic import op

revision = "0029_resume_catalogue_display"
down_revision = "0028_provider_redirects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE catalogue_change
        SET phase='display', available_at=now(), updated_at=now()
        WHERE phase='complete' AND note='Metadata rejected for unchanged evidence'
        """
    )


def downgrade() -> None:
    # A publication made after recovery remains valid after a downgrade.
    pass

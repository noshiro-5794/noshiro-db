"""Separate model confidence from the candidate retrieval score."""

from alembic import op

revision = "0030_matching_confidence"
down_revision = "0029_resume_catalogue_display"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ai_policy ADD COLUMN minimum_model_confidence numeric(5,4)")
    op.execute("UPDATE ai_policy SET minimum_model_confidence=minimum_score")
    op.execute(
        """
        ALTER TABLE ai_policy
            ALTER COLUMN minimum_model_confidence SET NOT NULL,
            ALTER COLUMN minimum_model_confidence SET DEFAULT 0.9950,
            ADD CONSTRAINT ai_policy_model_confidence_range
                CHECK (minimum_model_confidence BETWEEN 0 AND 1)
        """
    )


def downgrade() -> None:
    op.execute(
        "UPDATE ai_policy SET shadow_mode=true,updated_at=now() "
        "WHERE minimum_model_confidence<>minimum_score"
    )
    op.execute("ALTER TABLE ai_policy DROP COLUMN minimum_model_confidence")

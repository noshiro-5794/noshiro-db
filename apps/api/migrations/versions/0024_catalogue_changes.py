"""Persist incremental catalogue work and its delivery lease."""

from alembic import op

revision = "0024_catalogue_changes"
down_revision = "0023_media_asset_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE catalogue_change (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            entity_id uuid NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
            trigger text NOT NULL CHECK (trigger IN ('new_work', 'quarter_exit')),
            event_key text NOT NULL,
            phase text NOT NULL CHECK (phase IN ('refresh', 'match', 'display', 'complete')),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            available_at timestamptz NOT NULL DEFAULT now(),
            lease_token uuid,
            lease_until timestamptz,
            note text NOT NULL DEFAULT '',
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (entity_id, trigger, event_key),
            CHECK ((lease_token IS NULL) = (lease_until IS NULL))
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_catalogue_change_due ON catalogue_change (available_at,id) "
        "WHERE phase <> 'complete'"
    )


def downgrade() -> None:
    op.drop_table("catalogue_change")

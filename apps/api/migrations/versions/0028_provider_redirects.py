"""Record source redirects without replacing historical provider payloads."""

from alembic import op

revision = "0028_provider_redirects"
down_revision = "0027_catalogue_refresh_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE provider_record_redirect (
            source_record_id uuid PRIMARY KEY REFERENCES provider_record(id) ON DELETE CASCADE,
            target_record_id uuid NOT NULL REFERENCES provider_record(id),
            status_code smallint NOT NULL CHECK (status_code IN (301,302,303,307,308)),
            observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            fetch_id uuid REFERENCES ingest.source_fetch(id) ON DELETE SET NULL,
            merge_event_id uuid REFERENCES entity_merge_event(id),
            CHECK (source_record_id <> target_record_id)
        )
        """
    )
    op.create_index(
        "ix_provider_record_redirect_target", "provider_record_redirect", ["target_record_id"]
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE provider_record SET status='active',updated_at=now()
        FROM provider_record_redirect r WHERE id=r.source_record_id AND status='redirected'
        """
    )
    op.drop_table("provider_record_redirect")

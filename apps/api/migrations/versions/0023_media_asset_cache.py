"""Store provider cover cache pointers independently from their source URLs."""

import sqlalchemy as sa
from alembic import op

revision = "0023_media_asset_cache"
down_revision = "0022_scope_taxonomy_aliases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("media_asset", sa.Column("cached_url", sa.Text(), nullable=True))
    op.add_column("media_asset", sa.Column("cache_checked_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("media_asset", "cache_checked_at")
    op.drop_column("media_asset", "cached_url")

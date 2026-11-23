"""Record the embedding service and model for newly indexed chapters."""

from alembic import op
import sqlalchemy as sa

revision = "0043_chapter_embedding_space"
down_revision = "0042_book_profile_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chapter_embeddings", sa.Column("embedding_space", sa.String(64)))
    op.add_column("book_profiles", sa.Column("embedding_space", sa.String(64)))


def downgrade() -> None:
    op.drop_column("book_profiles", "embedding_space")
    op.drop_column("chapter_embeddings", "embedding_space")

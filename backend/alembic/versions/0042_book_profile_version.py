"""Track which sampling strategy produced each book profile."""

from alembic import op
import sqlalchemy as sa


revision = "0042_book_profile_version"
down_revision = "0041_book_classification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("book_profiles", sa.Column(
        "profile_version", sa.Integer(), nullable=False, server_default="1",
    ))


def downgrade() -> None:
    op.drop_column("book_profiles", "profile_version")

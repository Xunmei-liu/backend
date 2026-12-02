"""Preserve private PPTX inputs until background conversion succeeds."""

from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("slide_decks", sa.Column("source_type", sa.String(8), nullable=False, server_default="pdf"))
    op.add_column("slide_decks", sa.Column("source_data", sa.LargeBinary(), nullable=True))
    op.add_column("slide_decks", sa.Column("conversion_status", sa.String(16), nullable=False, server_default="ready"))
    op.add_column("slide_decks", sa.Column("conversion_error", sa.Text(), nullable=True))


def downgrade():
    for name in ("conversion_error", "conversion_status", "source_data", "source_type"):
        op.drop_column("slide_decks", name)

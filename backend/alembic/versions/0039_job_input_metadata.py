"""Keep inherited asset metadata with an in-flight job."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0039"
down_revision = "0038"
branch_labels = depends_on = None


def upgrade():
    op.add_column("jobs", sa.Column("input_metadata", sa.JSON().with_variant(JSONB(), "postgresql")))


def downgrade():
    op.drop_column("jobs", "input_metadata")

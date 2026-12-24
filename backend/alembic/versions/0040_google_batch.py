"""Gemini Batch API jobs and per-chat Google allowances."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0040"
down_revision = "0039"
branch_labels = depends_on = None


def upgrade():
    op.create_table("google_budgets", sa.Column("chat_id", sa.String(36), primary_key=True),
                    sa.Column("ceiling", sa.Float, nullable=False), sa.Column("spent", sa.Float, nullable=False))
    op.create_table("google_charges", sa.Column("node_id", UUID(as_uuid=True), primary_key=True),
                    sa.Column("chat_id", sa.String(36), nullable=False),
                    sa.Column("per_job", sa.Float, nullable=False), sa.Column("jobs", sa.Integer, nullable=False))
    op.create_table("google_batches", sa.Column("id", UUID(as_uuid=True), primary_key=True),
                    sa.Column("chat_id", sa.String(36)), sa.Column("model", sa.String(80), nullable=False),
                    sa.Column("job_ids", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
                    sa.Column("state", sa.String(16), nullable=False), sa.Column("name", sa.String(128)),
                    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))


def downgrade():
    for table in ("google_batches", "google_charges", "google_budgets"):
        op.drop_table(table)

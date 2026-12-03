"""Durable Tripo delivery and chat spending allowances."""
from alembic import op
import sqlalchemy as sa
from app.db.types import GUID, JSONVariant

revision = "0037"
down_revision = "0036"
branch_labels = depends_on = None


def upgrade():
    op.create_table("tripo_budgets", sa.Column("chat_id", sa.String(36), primary_key=True),
                    sa.Column("ceiling", sa.Integer, nullable=False), sa.Column("spent", sa.Integer, nullable=False))
    op.create_table("tripo_deliveries",
                    sa.Column("id", GUID(), primary_key=True), sa.Column("chat_id", sa.String(36), nullable=False),
                    sa.Column("tool", sa.String(80), nullable=False), sa.Column("intent", sa.String(128), nullable=False),
                    sa.Column("node_id", GUID(), nullable=False), sa.Column("project_id", GUID(), nullable=False),
                    sa.Column("arguments", JSONVariant, nullable=False), sa.Column("estimate", sa.Integer),
                    sa.Column("budgeted", sa.Boolean, nullable=False),
                    sa.Column("state", sa.String(24), nullable=False), sa.Column("task_id", sa.String(64)),
                    sa.Column("result", JSONVariant, nullable=False), sa.Column("next_check", sa.Float, nullable=False),
                    sa.Column("detail", sa.Text), sa.UniqueConstraint("chat_id", "tool", "intent"))


def downgrade():
    op.drop_table("tripo_deliveries")
    op.drop_table("tripo_budgets")

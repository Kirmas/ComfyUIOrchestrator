"""Split existing Studio multiview nodes by their saved model family."""
from alembic import op
import sqlalchemy as sa

revision = "0038"
down_revision = "0037"
branch_labels = depends_on = None

nodes = sa.table("nodes", sa.column("node_type", sa.String()), sa.column("params", sa.JSON()))
legacy = "native.tripo_multiview_to_model"
smart = "native.tripo_smart_low_poly_multiview"
hd = "native.tripo_high_poly_multiview"


def upgrade():
    op.execute(nodes.update().where(nodes.c.node_type == legacy).values(
        node_type=sa.case((nodes.c.params["model"].as_string() == "HD H3.5", hd), else_=smart)
    ))


def downgrade():
    # New HD nodes never needed a model selector. Restore it for the old reader.
    op.execute("""UPDATE nodes SET params = jsonb_set(COALESCE(params::jsonb, '{}'::jsonb),
               '{model}', '"HD H3.5"'), node_type = 'native.tripo_multiview_to_model'
               WHERE node_type = 'native.tripo_high_poly_multiview'""")
    op.execute(nodes.update().where(nodes.c.node_type == smart).values(node_type=legacy))

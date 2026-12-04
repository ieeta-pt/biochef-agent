"""The run directories the API process makes on a node, so a restart can find the ones it left (SPEC.md, section 6.5).

Revision ID: 0009
Revises: 0008
"""

from alembic import op
import sqlalchemy as sa
import store.types


revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('workspace_dir',
    sa.Column('path', sa.String(), nullable=False),
    sa.Column('kind', sa.String(), nullable=False),
    sa.Column('run_id', sa.String(), nullable=True),
    sa.Column('created_at', store.types.UtcDateTime(), nullable=False),
    sa.Column('remove_at', store.types.UtcDateTime(), nullable=True),
    sa.Column('removal_failed_at', store.types.UtcDateTime(), nullable=True),
    sa.PrimaryKeyConstraint('path', name=op.f('pk_workspace_dir'))
    )


def downgrade():
    op.drop_table('workspace_dir')

"""Whether LS Login refused the node's own client, for the Node screen (SPEC.md, 6.8).

In `own`, a refused client is a configuration problem: requests that need the
node's own token wait, and the data manager sees why.

Revision ID: 0012
Revises: 0011
"""

from alembic import op
import sqlalchemy as sa
import store.types


revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('node_status') as batch:
        batch.add_column(sa.Column('lslogin_client_refused', sa.String(), nullable=True))
        batch.add_column(sa.Column('lslogin_client_at', store.types.UtcDateTime(),
                                   nullable=True))


def downgrade():
    with op.batch_alter_table('node_status') as batch:
        batch.drop_column('lslogin_client_at')
        batch.drop_column('lslogin_client_refused')

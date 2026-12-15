"""The message sealed for each attempt is kept.

A released result whose attempt the coordinator let go waits for the next attempt
and is sealed again for it. The message of the lost attempt stays, given up, so a
run may hold one message of each kind that is not given up, and any number that
are.

Revision ID: 0015
Revises: 0014
"""

from alembic import op
import sqlalchemy as sa


revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None

LIVE = "abandoned_at IS NULL"


def upgrade():
    with op.batch_alter_table('outgoing_message', recreate='always') as batch:
        batch.drop_constraint('one_message_per_kind', type_='unique')
        batch.create_index('one_live_message_per_kind', ['run_id', 'kind'], unique=True,
                           sqlite_where=sa.text(LIVE), postgresql_where=sa.text(LIVE))


def downgrade():
    # Before this, a run held one message of each kind: the newest is the one kept.
    op.execute("DELETE FROM outgoing_message WHERE EXISTS ("
               "SELECT 1 FROM outgoing_message AS newer "
               "WHERE newer.run_id = outgoing_message.run_id "
               "AND newer.kind = outgoing_message.kind "
               "AND newer.id > outgoing_message.id)")
    with op.batch_alter_table('outgoing_message', recreate='always') as batch:
        batch.drop_index('one_live_message_per_kind', sqlite_where=sa.text(LIVE),
                         postgresql_where=sa.text(LIVE))
        batch.create_unique_constraint('one_message_per_kind', ['run_id', 'kind'])

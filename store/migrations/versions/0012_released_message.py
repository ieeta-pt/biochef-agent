"""A released result waits in the outbox too, so it is posted outside any transaction.

Revision ID: 0012
Revises: 0011
"""

from alembic import op


revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('outgoing_message', recreate='always') as batch:
        batch.drop_constraint(op.f('ck_outgoing_message_kind'), type_='check')
        batch.create_check_constraint(op.f('ck_outgoing_message_kind'), "kind IN ('withheld_result', 'released_result')")


def downgrade():
    op.execute("DELETE FROM outgoing_message WHERE kind = 'released_result'")
    with op.batch_alter_table('outgoing_message', recreate='always') as batch:
        batch.drop_constraint(op.f('ck_outgoing_message_kind'), type_='check')
        batch.create_check_constraint(op.f('ck_outgoing_message_kind'), "kind IN ('withheld_result')")

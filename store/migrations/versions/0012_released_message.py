"""A released result waits in the outbox too, so it is posted outside any transaction.

Its ciphertext is kept beside the signed document and cleared once sent or given
up; a message is given up when the coordinator no longer holds its task, and a
released result then ends `undelivered`.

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

EGRESS_BEFORE = ("'not_ready', 'rules_pending', 'awaiting_airlock', 'awaiting_review', "
                 "'released', 'withheld', 'sent'")


def upgrade():
    with op.batch_alter_table('outgoing_message', recreate='always') as batch:
        batch.drop_constraint(op.f('ck_outgoing_message_kind'), type_='check')
        batch.create_check_constraint(op.f('ck_outgoing_message_kind'), "kind IN ('withheld_result', 'released_result')")
        batch.add_column(sa.Column('ciphertext', sa.LargeBinary(), nullable=True))
        batch.add_column(sa.Column('abandoned_at', store.types.UtcDateTime(), nullable=True))
        batch.add_column(sa.Column('abandoned_reason', sa.String(), nullable=True))
    with op.batch_alter_table('run_summary', recreate='always') as batch:
        batch.drop_constraint(op.f('ck_run_summary_egress_state'), type_='check')
        batch.create_check_constraint(op.f('ck_run_summary_egress_state'),
                                      f"egress_state IN ({EGRESS_BEFORE}, 'undelivered')")


def downgrade():
    # Before this, a released result that was never sent stayed released.
    op.execute("UPDATE run_summary SET egress_state = 'released' "
               "WHERE egress_state = 'undelivered'")
    with op.batch_alter_table('run_summary', recreate='always') as batch:
        batch.drop_constraint(op.f('ck_run_summary_egress_state'), type_='check')
        batch.create_check_constraint(op.f('ck_run_summary_egress_state'),
                                      f"egress_state IN ({EGRESS_BEFORE})")
    op.execute("DELETE FROM outgoing_message WHERE kind = 'released_result'")
    with op.batch_alter_table('outgoing_message', recreate='always') as batch:
        batch.drop_column('abandoned_reason')
        batch.drop_column('abandoned_at')
        batch.drop_column('ciphertext')
        batch.drop_constraint(op.f('ck_outgoing_message_kind'), type_='check')
        batch.create_check_constraint(op.f('ck_outgoing_message_kind'), "kind IN ('withheld_result')")

"""Tasks the coordinator delivered, and whether their verdict went back (SPEC.md, section 8).

Revision ID: 0011
Revises: 0010
"""

from alembic import op
import sqlalchemy as sa
import store.types


revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('task',
    sa.Column('task_id', sa.String(), nullable=False),
    sa.Column('attempt', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('lease_id', sa.String(), nullable=False),
    sa.Column('request_id', sa.String(), nullable=False),
    sa.Column('received_at', store.types.UtcDateTime(), nullable=False),
    sa.Column('answered_at', store.types.UtcDateTime(), nullable=True),
    sa.Column('refusal_id', sa.Integer(), nullable=True),
    sa.Column('ended', sa.String(), nullable=True),
    sa.Column('event_seq', sa.Integer(), server_default='0', nullable=False),
    sa.Column('lost_at', store.types.UtcDateTime(), nullable=True),
    sa.Column('lost_reason', sa.String(), nullable=True),
    sa.PrimaryKeyConstraint('task_id', 'attempt', name=op.f('pk_task'))
    )


def downgrade():
    op.drop_table('task')

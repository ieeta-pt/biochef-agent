"""A study can end earlier than its versions say, by an end its proposer signed.

Revision ID: 0020
Revises: 0019
"""

from alembic import op
import sqlalchemy as sa
import store.types


revision = '0020'
down_revision = '0019'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('study_end',
    sa.Column('study_id', sa.String(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('ends_at', store.types.UtcDateTime(), nullable=False),
    sa.Column('at', store.types.UtcDateTime(), nullable=False),
    sa.Column('raw', sa.LargeBinary(), nullable=False),
    sa.Column('received_at', store.types.UtcDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['study_id'], ['study.id'],
                            name=op.f('fk_study_end_study_id_study')),
    sa.PrimaryKeyConstraint('study_id', 'version', name=op.f('pk_study_end'))
    )


def downgrade():
    op.drop_table('study_end')

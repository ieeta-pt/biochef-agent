"""Acceptances, REMS applications and the study's end (SPEC.md, sections 6.1 and 6.8).

Revision ID: 0010
Revises: 0009
"""

from alembic import op
import sqlalchemy as sa
import store.types


revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('study_version') as batch:
        batch.add_column(sa.Column('ends_at', store.types.UtcDateTime(), nullable=True))
    op.create_table('acceptance',
    sa.Column('study_version_id', sa.Integer(), nullable=False),
    sa.Column('member', sa.String(), nullable=False),
    sa.Column('at', store.types.UtcDateTime(), nullable=False),
    sa.Column('raw', sa.LargeBinary(), nullable=False),
    sa.Column('sealed_hash', sa.String(), nullable=False),
    sa.Column('rems_application_id', sa.Integer(), nullable=True),
    sa.Column('rems_state', sa.String(), nullable=True),
    sa.Column('rems_checked_at', store.types.UtcDateTime(), nullable=True),
    sa.Column('received_at', store.types.UtcDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['study_version_id'], ['study_version.id'],
                            name=op.f('fk_acceptance_study_version_id_study_version')),
    sa.PrimaryKeyConstraint('study_version_id', 'member', name=op.f('pk_acceptance'))
    )


def downgrade():
    op.drop_table('acceptance')
    with op.batch_alter_table('study_version') as batch:
        batch.drop_column('ends_at')

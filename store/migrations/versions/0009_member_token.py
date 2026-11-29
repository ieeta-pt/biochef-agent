"""Members' LS Login tokens, sealed to this node (SPEC.md, section 6.8).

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
    op.create_table('member_token',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('study_version_id', sa.Integer(), nullable=False),
    sa.Column('member', sa.String(), nullable=False),
    sa.Column('ls_aai_id', sa.String(), nullable=False),
    sa.Column('sealed_hash', sa.String(), nullable=False),
    sa.Column('token', sa.LargeBinary(), nullable=True),
    sa.Column('state', sa.String(), nullable=False),
    sa.Column('ends_at', store.types.UtcDateTime(), nullable=False),
    sa.Column('received_at', store.types.UtcDateTime(), nullable=False),
    sa.Column('renewed_at', store.types.UtcDateTime(), nullable=True),
    sa.Column('claimed_at', store.types.UtcDateTime(), nullable=True),
    sa.Column('error', sa.String(), nullable=True),
    sa.CheckConstraint("state IN ('new', 'active', 'rejected', 'revoked')",
                       name=op.f('ck_member_token_state')),
    sa.ForeignKeyConstraint(['study_version_id'], ['study_version.id'],
                            name=op.f('fk_member_token_study_version_id_study_version')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_member_token')),
    sa.UniqueConstraint('study_version_id', 'member', 'sealed_hash',
                        name=op.f('uq_member_token_study_version_id_member_sealed_hash'))
    )


def downgrade():
    op.drop_table('member_token')

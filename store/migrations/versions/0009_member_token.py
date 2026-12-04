"""Member tokens (SPEC.md, section 6.8): the token in a request, and the node's own.

A request names the digest of the member's access token sealed to this node, and
keeps the sealed token until its checks and reads are done. A node in `own` mode
keeps a refresh token of its own per member and study version, from exchanging the
token of one of their requests.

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
    with op.batch_alter_table('request') as batch:
        batch.add_column(sa.Column('token_digest', sa.String(), nullable=True))
        batch.add_column(sa.Column('sealed_token', sa.LargeBinary(), nullable=True))
    op.create_table('member_token',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('study_version_id', sa.Integer(), nullable=False),
    sa.Column('member', sa.String(), nullable=False),
    sa.Column('ls_aai_id', sa.String(), nullable=False),
    sa.Column('request_id', sa.String(), nullable=False),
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
    sa.UniqueConstraint('study_version_id', 'member', 'request_id',
                        name=op.f('uq_member_token_study_version_id_member_request_id'))
    )


def downgrade():
    op.drop_table('member_token')
    with op.batch_alter_table('request') as batch:
        batch.drop_column('sealed_token')
        batch.drop_column('token_digest')

"""A request can be refused as `key_not_listed` (SPEC.md, section 6.3, check 1).

Its signature is valid, and a newer version the node holds, signed with the
proposer key the approved version lists, no longer lists that key for the member.

Revision ID: 0016
Revises: 0015
"""

from alembic import op


revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None

BEFORE = ('bad_signature', 'wrong_node', 'study_not_approved',
          'workflow_not_approved', 'dataset_not_in_study', 'expired',
          'replay', 'cannot_decrypt', 'hash_mismatch', 'visa_missing',
          'dataset_not_bound')
WITH_KEY_NOT_LISTED = ('bad_signature', 'key_not_listed', 'wrong_node',
                       'study_not_approved', 'workflow_not_approved',
                       'dataset_not_in_study', 'expired', 'replay', 'cannot_decrypt',
                       'hash_mismatch', 'visa_missing', 'dataset_not_bound')


def _codes(codes):
    return ", ".join(f"'{code}'" for code in codes)


def upgrade():
    with op.batch_alter_table('request') as batch:
        batch.drop_constraint(op.f('ck_request_failed_check'), type_='check')
        batch.create_check_constraint(op.f('ck_request_failed_check'),
                                      f"failed_check IN ({_codes(WITH_KEY_NOT_LISTED)})")


def downgrade():
    # A refusal that names this code has no code before it.
    op.execute("DELETE FROM request WHERE failed_check = 'key_not_listed'")
    with op.batch_alter_table('request') as batch:
        batch.drop_constraint(op.f('ck_request_failed_check'), type_='check')
        batch.create_check_constraint(op.f('ck_request_failed_check'),
                                      f"failed_check IN ({_codes(BEFORE)})")

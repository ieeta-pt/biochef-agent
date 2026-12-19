"""Check 10 says why it refused (SPEC.md, section 6.3, check 10).

`token_invalid` when the request's token could not be used, and `access_revoked`
when REMS shows access that was approved and then revoked. Everything else stays
`visa_missing`.

Revision ID: 0017
Revises: 0016
"""

from alembic import op


revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None

BEFORE = ('bad_signature', 'key_not_listed', 'wrong_node', 'study_not_approved',
          'workflow_not_approved', 'dataset_not_in_study', 'expired', 'replay',
          'cannot_decrypt', 'hash_mismatch', 'visa_missing', 'dataset_not_bound')
WITH_CHECK_10_CODES = ('bad_signature', 'key_not_listed', 'wrong_node',
                       'study_not_approved', 'workflow_not_approved',
                       'dataset_not_in_study', 'expired', 'replay', 'cannot_decrypt',
                       'hash_mismatch', 'token_invalid', 'visa_missing',
                       'access_revoked', 'dataset_not_bound')


def _codes(codes):
    return ", ".join(f"'{code}'" for code in codes)


def upgrade():
    with op.batch_alter_table('request') as batch:
        batch.drop_constraint(op.f('ck_request_failed_check'), type_='check')
        batch.create_check_constraint(op.f('ck_request_failed_check'),
                                      f"failed_check IN ({_codes(WITH_CHECK_10_CODES)})")


def downgrade():
    # Before this, both were visa_missing, which is what they become again.
    op.execute("UPDATE request SET failed_check = 'visa_missing' "
               "WHERE failed_check IN ('token_invalid', 'access_revoked')")
    with op.batch_alter_table('request') as batch:
        batch.drop_constraint(op.f('ck_request_failed_check'), type_='check')
        batch.create_check_constraint(op.f('ck_request_failed_check'),
                                      f"failed_check IN ({_codes(BEFORE)})")

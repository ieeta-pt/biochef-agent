"""A request can be refused as `study_ended` (SPEC.md, section 6.3, check 3).

The version it names is approved here, and its `ends_at` has passed.

Revision ID: 0019
Revises: 0018
"""

from alembic import op


revision = '0019'
down_revision = '0018'
branch_labels = None
depends_on = None

BEFORE = ('bad_signature', 'key_not_listed', 'wrong_node', 'study_not_approved',
          'workflow_not_approved', 'dataset_not_in_study', 'expired', 'replay',
          'cannot_decrypt', 'hash_mismatch', 'token_invalid', 'visa_missing',
          'access_revoked', 'dataset_not_bound')
WITH_STUDY_ENDED = ('bad_signature', 'key_not_listed', 'wrong_node',
                    'study_not_approved', 'study_ended', 'workflow_not_approved',
                    'dataset_not_in_study', 'expired', 'replay', 'cannot_decrypt',
                    'hash_mismatch', 'token_invalid', 'visa_missing',
                    'access_revoked', 'dataset_not_bound')


def _codes(codes):
    return ", ".join(f"'{code}'" for code in codes)


def upgrade():
    with op.batch_alter_table('request') as batch:
        batch.drop_constraint(op.f('ck_request_failed_check'), type_='check')
        batch.create_check_constraint(op.f('ck_request_failed_check'),
                                      f"failed_check IN ({_codes(WITH_STUDY_ENDED)})")


def downgrade():
    # Before this, the node had no code for an ended study; check 3 is the line
    # it failed, so it goes back to the code check 3 had.
    op.execute("UPDATE request SET failed_check = 'study_not_approved' "
               "WHERE failed_check = 'study_ended'")
    with op.batch_alter_table('request') as batch:
        batch.drop_constraint(op.f('ck_request_failed_check'), type_='check')
        batch.create_check_constraint(op.f('ck_request_failed_check'),
                                      f"failed_check IN ({_codes(BEFORE)})")

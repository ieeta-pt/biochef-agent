"""Who is in a study now, which a newer version can change before it is approved.

The approved version decides what runs. Who may sign, and to whom a result may be
sealed, is decided by the newest version the node holds that counts: the approved
one, or a newer one whose proposer is the approved version's proposer and lists
the same signing key for them. node/intake.py keeps a version only when it
verifies against the key it lists for its proposer, so such a version was signed
with the proposer key this node approved. A newer version signed with any other
key takes nobody out until the data manager approves it.

Withdrawing the approved version brings no key back: with none approved, the last
one this node approved stands in its place, for the results still to leave.
"""

from store import repo


def same_signing_key(one, other):
    """The same P-256 key: kty, crv, x and y, never the JWK compared as text."""
    if not isinstance(one, dict) or not isinstance(other, dict):
        return False
    return all(one.get(field) == other.get(field) for field in ("kty", "crv", "x", "y"))


def _proposer_key(session, version):
    return next((row.signing_key for row in repo.member_keys(session, version.id)
                 if row.member == version.proposer), None)


def deciding_version(session, study_id):
    """The version that decides who is in the study, or None when none was approved.

    The highest newer version that counts, whatever its state, or else the approved
    one. With none approved now, the last one withdrawn takes its place.
    """
    approved = repo.last_approved_version(session, study_id)
    if approved is None:
        return None
    key = _proposer_key(session, approved)
    for version in repo.study_versions(session, study_id):
        if version.version <= approved.version:
            break
        if (version.proposer == approved.proposer
                and same_signing_key(_proposer_key(session, version), key)):
            return version
    return approved


def lists(session, version, member, signing_key, result_key=None):
    """Whether `version` lists `member` with this signing key, and with this result
    key when one is given."""
    row = next((row for row in repo.member_keys(session, version.id)
                if row.member == member), None)
    if row is None or not same_signing_key(row.signing_key, signing_key):
        return False
    return result_key is None or row.result_key == result_key

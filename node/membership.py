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


def counts(session, version, approved):
    """Whether `version`, newer than the approved one, can decide who is in the
    study: the same proposer, listing the same signing key for them."""
    return (version.version > approved.version
            and version.proposer == approved.proposer
            and same_signing_key(_proposer_key(session, version),
                                 _proposer_key(session, approved)))


def deciding_version(session, study_id):
    """The version that decides who is in the study, or None when none was approved.

    The highest newer version that counts, whatever its state, or else the approved
    one. With none approved now, the last one withdrawn takes its place.
    """
    approved = repo.last_approved_version(session, study_id)
    if approved is None:
        return None
    for version in repo.study_versions(session, study_id):
        if version.version <= approved.version:
            break
        if counts(session, version, approved):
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


def keys_still_listed(session, request):
    """Whether the version that decides who is in the study still lists the member
    of `request` with the signing key and the result key of the version it named.
    What sealing and posting check, and what the Run screen warns about."""
    deciding = deciding_version(session, request.study_id)
    named = repo.study_version_named(session, request.study_id, request.study_version)
    if deciding is None or (named is not None and deciding.id == named.id):
        return True
    key = next((row for row in repo.member_keys(session, named.id)
                if row.member == request.member), None) if named is not None else None
    return key is not None and lists(session, deciding, request.member,
                                     key.signing_key, key.result_key)

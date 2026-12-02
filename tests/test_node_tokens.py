"""node/tokens.py: members' LS Login tokens, against a fake LS Login that rotates."""

import itertools
import threading
from datetime import timedelta

import pytest

from node import age, identity, keys, lslogin, review, tokens
from store import db, repo
from store.states import SubjectType, TokenState
from tests.fixtures.federation import Member
from tests.store_support import NOW, add_version, fresh_database

ANA = "m-01@example.org"
ANA_SUB = "ana@example.org"


class FakeLsLogin:
    """Rotates on every renewal: the token renewed stops working, as LS Login's does."""

    def __init__(self, sub=ANA):
        self.valid = {}
        self.refreshes = 0
        self.revoked = []
        self.sub = sub
        self._numbers = itertools.count()
        self.gate = None
        self.expires_in = 3600
        self.identify_failure = None    # raised by identify, after the rotation
        self.rotated_with = []

    def issue(self):
        token = f"rt-{next(self._numbers)}-SECRET"
        self.valid[token] = True
        return token

    def rotate(self, token):
        if self.gate:
            self.gate.wait(5)
        self.refreshes += 1
        self.rotated_with.append(token)
        if not self.valid.pop(token, False):
            raise lslogin.TokenRejected("invalid_token")
        return lslogin.Rotation(refresh_token=self.issue(), access_token=f"at-{self.refreshes}",
                                expires_in=self.expires_in)

    def identify(self, rotation):
        if self.identify_failure:
            raise self.identify_failure
        return lslogin.Grant(sub=self.sub, access_token=rotation.access_token,
                             refresh_token=rotation.refresh_token,
                             expires_in=rotation.expires_in)

    def refresh(self, token):
        return self.identify(self.rotate(token))

    def revoke(self, token):
        self.revoked.append(token)
        self.valid.pop(token, None)


@pytest.fixture
def node(tmp_path):
    url, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        version = add_version(session).id
    made = keys.generate()
    fake = FakeLsLogin()
    return engine, made, fake, version, tokens.Vault(engine, made, fake)


def seal(made, fake):
    token = fake.issue()
    return token, age.encrypt(age.recipient(made), token.encode())


def store(vault, version, sealed, ends_at=NOW + timedelta(days=90)):
    with db.writing(vault.bind) as session:
        return vault.store_sealed(session, study_version_id=version, member="m-01",
                                  ls_aai_id=ANA, sealed=sealed,
                                  expected_hash=tokens.sealed_hash(sealed),
                                  ends_at=ends_at, now=NOW).id


def row(engine, token_id):
    with db.reading(engine) as session:
        return repo.get_member_token(session, token_id)


def test_a_sealed_token_is_renewed_once_and_kept_encrypted(node):
    engine, made, fake, version, vault = node
    original, sealed = seal(made, fake)
    token_id = store(vault, version, sealed)
    assert vault.access_for(version, "m-01", NOW) == "at-1"
    stored = row(engine, token_id)
    assert stored.state == TokenState.ACTIVE.value and stored.renewed_at == NOW
    assert original not in fake.valid and len(fake.valid) == 1
    raw = engine.raw_connection().execute("select token from member_token").fetchone()[0]
    assert b"SECRET" not in raw
    assert age.decrypt(made, raw).decode() in fake.valid


def test_a_token_the_acceptance_does_not_name_is_refused(node):
    engine, made, fake, version, vault = node
    _, sealed = seal(made, fake)
    with db.writing(engine) as session, pytest.raises(ValueError, match="acceptance"):
        vault.store_sealed(session, study_version_id=version, member="m-01", ls_aai_id=ANA,
                           sealed=sealed, expected_hash="sha256:" + "0" * 64,
                           ends_at=NOW, now=NOW)


def test_a_token_for_someone_else_is_rejected_and_revoked(node):
    engine, made, fake, version, vault = node
    fake.sub = "bruno@example.org"
    token_id = store(vault, version, seal(made, fake)[1])
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW)
    assert row(engine, token_id).error == "wrong_member"
    assert fake.revoked and not fake.valid


def test_two_threads_make_one_renewal(node):
    engine, made, fake, version, vault = node
    store(vault, version, seal(made, fake)[1])
    fake.gate = threading.Event()
    got = []
    threads = [threading.Thread(target=lambda: got.append(vault.access_for(version, "m-01", NOW)))
               for _ in range(2)]
    for thread in threads:
        thread.start()
    fake.gate.set()
    for thread in threads:
        thread.join()
    assert got == ["at-1", "at-1"] and fake.refreshes == 1


def test_a_copy_renewed_elsewhere_rejects_the_nodes_token(node, tmp_path, monkeypatch):
    engine, made, fake, version, vault = node
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    token_id = store(vault, version, seal(made, fake)[1])
    vault.access_for(version, "m-01", NOW)
    held = age.decrypt(made, row(engine, token_id).token).decode()
    fake.refresh(held)                     # someone with a copy renews first
    vault._access.clear()
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW + timedelta(days=1))
    rejected = row(engine, token_id)
    assert (rejected.state, rejected.error, rejected.token) == ("rejected", "invalid_token", None)
    assert '"event":"node.token.rejected"' in (tmp_path / "audit.jsonl").read_text()


def test_an_interrupted_renewal_says_so_when_it_is_refused(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    vault.access_for(version, "m-01", NOW)
    fake.valid.clear()                     # the rotated token died with the crash
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).claimed_at = NOW
    vault._access.clear()
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW + timedelta(hours=1))
    assert row(engine, token_id).error == "renewal_interrupted"


def test_an_outage_keeps_the_token(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])

    def down(token):
        raise lslogin.Unavailable("down")

    fake.rotate = down
    with pytest.raises(lslogin.Unavailable):
        vault.access_for(version, "m-01", NOW)
    kept = row(engine, token_id)
    assert (kept.state, kept.claimed_at) == ("new", None)


def test_the_sweep_renews_old_tokens_and_leaves_fresh_ones(node):
    engine, made, fake, version, vault = node
    store(vault, version, seal(made, fake)[1])
    vault.sweep(NOW)
    assert fake.refreshes == 1
    vault._access.clear()
    vault.sweep(NOW + timedelta(days=1))
    assert fake.refreshes == 1
    vault.sweep(NOW + timedelta(seconds=tokens.RENEW_EVERY))
    assert fake.refreshes == 2


def test_the_sweep_revokes_at_ends_at(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1], ends_at=NOW + timedelta(days=2))
    vault.sweep(NOW)
    vault.sweep(NOW + timedelta(days=2))
    ended = row(engine, token_id)
    assert (ended.state, ended.error, ended.token) == ("revoked", "ends_at", None)
    assert fake.revoked and not fake.valid
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW + timedelta(days=2))


def test_a_new_acceptance_replaces_the_old_token(node):
    engine, made, fake, version, vault = node
    old = store(vault, version, seal(made, fake)[1])
    vault.sweep(NOW)
    new = store(vault, version, seal(made, fake)[1])
    vault.sweep(NOW + timedelta(minutes=1))
    assert row(engine, old).state == "revoked" and row(engine, old).error == "replaced"
    assert row(engine, new).state == "active"


# A version that can no longer run gives its tokens back, once no undo can reopen it.

@pytest.fixture(autouse=True)
def audit_trail(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))


def approve(vault, version_id):
    with db.writing(vault.bind) as session:
        return review.approve_study(session, vault.keys, node="n", version_id=version_id,
                                    user="dm", dac_confirmed=True, now=NOW).id


def send(vault, decision_id):
    with db.writing(vault.bind) as session:
        repo.claim_for_posting(session, decision_id, NOW)


def latest_decision(vault, version_id):
    with db.reading(vault.bind) as session:
        return repo.decisions_about(session, SubjectType.STUDY_VERSION, version_id)[0].id


def newer_version(vault):
    with db.writing(vault.bind) as session:
        return add_version(session, 2).id


def end_by_supersession(vault, version):
    """v1 approved, then replaced: the decision that ended it is its withdrawal."""
    approve(vault, version)
    approve(vault, newer_version(vault))
    return latest_decision(vault, version)


def end_while_pending(vault, version):
    """v1 never approved: it ends when v2's approval does."""
    return approve(vault, newer_version(vault))


def end_by_withdrawal(vault, version):
    approve(vault, version)
    with db.writing(vault.bind) as session:
        return review.withdraw_study(session, vault.keys, node="n", version_id=version,
                                     user="dm", now=NOW).id


def end_by_refusal(vault, version):
    with db.writing(vault.bind) as session:
        return review.refuse_study(session, vault.keys, node="n", version_id=version,
                                   user="dm", now=NOW).id


@pytest.mark.parametrize(("end", "reason"), [
    (end_by_supersession, "superseded"), (end_while_pending, "superseded"),
    (end_by_withdrawal, "withdrawn"), (end_by_refusal, "refused")],
    ids=["superseded", "superseded while pending", "withdrawn", "refused"])
def test_an_ended_version_gives_its_tokens_back_once_its_decision_has_left(node, end, reason):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    vault.sweep(NOW)
    decision = end(vault, version)
    vault.sweep(NOW + timedelta(minutes=1))
    assert row(engine, token_id).state == "active"     # it could still be undone
    send(vault, decision)
    vault.sweep(NOW + timedelta(minutes=2))
    ended = row(engine, token_id)
    assert (ended.state, ended.error, ended.token) == ("revoked", reason, None)
    assert fake.revoked and not fake.valid


def test_an_undo_before_the_decision_leaves_keeps_the_tokens(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    vault.sweep(NOW)
    approve(vault, version)
    replacing = approve(vault, newer_version(vault))
    with db.writing(engine) as session:
        review.undo(session, replacing, user="dm", now=NOW)
    vault.sweep(NOW + timedelta(minutes=1))
    with db.reading(engine) as session:
        assert repo.get_study_version(session, version).state == "approved"
        assert repo.ended_for_good(session, [version]) == {}
    assert row(engine, token_id).state == "active" and not fake.revoked


def test_a_version_superseded_while_pending_waits_for_the_approval_that_replaced_it(node):
    # v1's approval has left, but only v3's can make v2 final, and it can still be undone.
    engine, made, fake, version, vault = node
    send(vault, approve(vault, version))
    with db.writing(engine) as session:
        waiting = add_version(session, 2).id
        newest = add_version(session, 3).id
    token_id = store(vault, waiting, seal(made, fake)[1])
    vault.sweep(NOW)
    replacing = approve(vault, newest)
    vault.sweep(NOW + timedelta(minutes=1))
    assert row(engine, token_id).state == "active"
    send(vault, replacing)
    vault.sweep(NOW + timedelta(minutes=2))
    assert row(engine, token_id).error == "superseded"


def test_the_tokens_of_the_approved_version_stay_when_an_older_one_ends(node):
    engine, made, fake, version, vault = node
    approve(vault, version)
    replacing = approve(vault, newer_version(vault))
    send(vault, replacing)
    send(vault, latest_decision(vault, version))
    with db.reading(engine) as session:
        newer = repo.study_version_named(session, "st-01", 2).id
    token_id = store(vault, newer, seal(made, fake)[1])
    vault.sweep(NOW)
    assert row(engine, token_id).state == "active"


def _held(made, engine, token_id):
    return age.decrypt(made, row(engine, token_id).token).decode()


@pytest.mark.parametrize("failure", [
    lslogin.Unavailable("LS Login's keys could not be found"),
    lslogin.Unavailable("LS Login UserInfo: URLError"),
    lslogin.Unavailable("LS Login returned no access token"),
], ids=["keys", "userinfo", "no access token"])
def test_a_rotated_token_is_kept_when_it_cannot_be_checked_yet(node, failure):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    fake.identify_failure = failure
    with pytest.raises(lslogin.Unavailable):
        vault.access_for(version, "m-01", NOW)
    kept = row(engine, token_id)
    assert (kept.state, kept.claimed_at, kept.error) == ("new", None, None)
    rotated = _held(made, engine, token_id)
    assert rotated in fake.valid            # the token LS Login handed back, not the spent one
    fake.identify_failure = None
    assert vault.access_for(version, "m-01", NOW + timedelta(minutes=1)) == "at-2"
    assert fake.rotated_with[-1] == rotated
    assert row(engine, token_id).state == "active"


def test_an_id_token_that_does_not_verify_gives_the_rotated_token_back(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    fake.identify_failure = lslogin.TokenRejected("id_token_invalid")
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW)
    rejected = row(engine, token_id)
    assert (rejected.state, rejected.error, rejected.token) == ("rejected", "id_token_invalid", None)
    assert fake.revoked and not fake.valid


def test_a_renewal_under_way_elsewhere_is_waited_for(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).claimed_at = NOW - timedelta(
            seconds=tokens.CLAIM_SECONDS - 1)
    with pytest.raises(lslogin.Unavailable, match="being renewed"):
        vault.access_for(version, "m-01", NOW)
    assert fake.refreshes == 0
    assert row(engine, token_id).claimed_at is not None


def test_a_claim_past_its_time_is_taken_over(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).claimed_at = NOW - timedelta(
            seconds=tokens.CLAIM_SECONDS)
    assert vault.access_for(version, "m-01", NOW) == "at-1"
    assert row(engine, token_id).state == "active"


def test_a_sealed_token_that_does_not_match_its_hash_is_rejected(node):
    engine, made, fake, version, vault = node
    token_id = store(vault, version, seal(made, fake)[1])
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).token = age.encrypt(
            age.recipient(made), fake.issue().encode())     # another token, same key
    with pytest.raises(tokens.NoToken, match="hash"):
        vault.access_for(version, "m-01", NOW)
    assert row(engine, token_id).error == "cannot_open" and fake.refreshes == 0


def test_an_access_token_is_reused_only_while_it_has_long_enough(node, monkeypatch):
    engine, made, fake, version, vault = node
    store(vault, version, seal(made, fake)[1])
    clock = [1000.0]
    monkeypatch.setattr(tokens.time, "monotonic", lambda: clock[0])
    assert vault.access_for(version, "m-01", NOW) == "at-1"
    clock[0] += 3600 - 200                  # 200 s left
    assert vault.access_for(version, "m-01", NOW) == "at-1"
    assert vault.access_for(version, "m-01", NOW, valid_for=300) == "at-2"
    clock[0] += 3600 - 59                   # under the default margin
    assert vault.access_for(version, "m-01", NOW) == "at-3"


def test_the_renewal_interval_is_checked(monkeypatch):
    monkeypatch.setenv("BIOCHEF_TOKEN_RENEW_EVERY", str(31 * 24 * 3600))
    with pytest.raises(ValueError, match="31 days"):
        tokens._renew_every()
    monkeypatch.setenv("BIOCHEF_TOKEN_RENEW_EVERY", "86400")
    assert tokens._renew_every() == 86400



class WithClaims(FakeLsLogin):
    """Hands back verified ID-token claims, with the nonce of the login that got the token."""

    def __init__(self, nonce):
        super().__init__(sub=ANA_SUB)
        self.nonce = nonce

    def identify(self, rotation):
        grant = super().identify(rotation)
        return lslogin.Grant(sub=grant.sub, access_token=grant.access_token,
                             refresh_token=grant.refresh_token, expires_in=3600,
                             claims={"sub": ANA_SUB, "nonce": self.nonce, "name": "Ana"})


@pytest.mark.parametrize("binds", [True, False], ids=["keys nonce", "another nonce"])
def test_the_first_renewal_verifies_a_member_whose_binding_token_expired(tmp_path, binds):
    _, engine = fresh_database(tmp_path)
    made = keys.generate()
    signing_key = Member().jwk()
    result_key = age.recipient(keys.generate())
    with db.writing(engine) as session:
        version = repo.add_study_version(
            session, study_id="st-01", version=1, digest="sha256:st-01-1", raw=b"{}",
            goal="A study", proposer="m-01", members=[{"member": "m-01"}], nodes=[],
            datasets=["EGAD1"], output_rules={}, now=NOW).id
        repo.add_member_key(session, study_version_id=version, member="m-01",
                            ls_aai_id=ANA_SUB, signing_key=signing_key,
                            result_key=result_key, binding_token="expired")
        session.flush()
        repo.mark_identity_failed(session, version, "m-01", identity.EXPIRED)
    fake = WithClaims(identity.member_keys_nonce(signing_key, result_key) if binds
                      else "another-login")
    vault = tokens.Vault(engine, made, fake)
    sealed = age.encrypt(age.recipient(made), fake.issue().encode())
    with db.writing(engine) as session:
        vault.store_sealed(session, study_version_id=version, member="m-01", ls_aai_id=ANA_SUB,
                           sealed=sealed, expected_hash=tokens.sealed_hash(sealed),
                           ends_at=NOW + timedelta(days=9), now=NOW)
    vault.access_for(version, "m-01", NOW)
    with db.reading(engine) as session:
        key = repo.member_keys(session, version)[0]
    assert key.identity_verified is binds
    assert (key.display_name, key.identity_error) == (
        ("Ana", None) if binds else (None, identity.EXPIRED))

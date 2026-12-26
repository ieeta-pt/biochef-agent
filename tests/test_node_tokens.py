"""node/tokens.py: the node's own LS Login tokens (`own`), against a fake LS Login."""

import itertools
import threading
from datetime import timedelta

import pytest

from node import age, keys, lslogin, review, tokens
from store import db, repo
from store.errors import Conflict
from store.states import SubjectType
from tests.store_support import NOW, add_version, fresh_database

ANA = "m-01@example.org"
ENDS = NOW + timedelta(days=90)


class FakeLsLogin:
    """Exchanges a member's access token, and rotates on every renewal: the token
    renewed stops working, as LS Login's does."""

    def __init__(self, sub=ANA):
        self.valid = {}
        self.refreshes = 0
        self.exchanges = 0
        self.refused = set()             # access tokens LS Login will not exchange
        self.revoked = []
        self.sub = sub
        self._numbers = itertools.count()
        self.gate = None
        self.expires_in = 3600
        self.identify_failure = None    # raised by identify, after the exchange or rotation
        self.rotated_with = []

    def issue(self):
        token = f"rt-{next(self._numbers)}-SECRET"
        self.valid[token] = True
        return token

    def exchange(self, access_token):
        if self.gate:
            self.gate.wait(5)
        self.exchanges += 1
        if access_token in self.refused:
            raise lslogin.TokenRejected("invalid_token")
        return lslogin.Rotation(refresh_token=self.issue(),
                                access_token=f"ax-{self.exchanges}",
                                expires_in=self.expires_in)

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


@pytest.fixture(autouse=True)
def audit_trail(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))


@pytest.fixture
def node(tmp_path):
    url, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        version = add_version(session).id
    made = keys.generate()
    fake = FakeLsLogin()
    return engine, made, fake, version, tokens.Vault(engine, made, fake)


def exchange(vault, version, request_id="rq-1", *, access="member-at", ends_at=ENDS,
             now=NOW):
    """The member's request `request_id` comes with `access`: exchange it, return the row."""
    vault.exchange_for(version, "m-01", ls_aai_id=ANA, request_id=request_id,
                       access_token=access, ends_at=ends_at, now=now)
    with db.reading(vault.bind) as session:
        return repo.token_from_request(session, version, "m-01", request_id).id


def row(engine, token_id):
    with db.reading(engine) as session:
        return repo.get_member_token(session, token_id)


def _held(made, engine, token_id):
    return age.decrypt(made, row(engine, token_id).token).decode()


def test_a_requests_token_is_exchanged_for_one_kept_encrypted(node, tmp_path):
    engine, made, fake, version, vault = node
    got = vault.exchange_for(version, "m-01", ls_aai_id=ANA, request_id="rq-1",
                             access_token="member-at", ends_at=ENDS, now=NOW)
    assert got == "ax-1" and fake.exchanges == 1 and fake.refreshes == 0
    with db.reading(engine) as session:
        kept = repo.current_token(session, version, "m-01")
    assert (kept.state, kept.request_id, kept.renewed_at, kept.ends_at) == (
        "active", "rq-1", NOW, ENDS)
    raw = engine.raw_connection().execute("select token from member_token").fetchone()[0]
    assert b"SECRET" not in raw and b"member-at" not in raw
    assert age.decrypt(made, raw).decode() in fake.valid
    trail = (tmp_path / "audit.jsonl").read_text()
    assert '"event":"node.token.active"' in trail and '"request_id":"rq-1"' in trail


def test_the_next_request_uses_the_token_held(node):
    engine, made, fake, version, vault = node
    first = exchange(vault, version, "rq-1")
    got = vault.exchange_for(version, "m-01", ls_aai_id=ANA, request_id="rq-2",
                             access_token="another-at", ends_at=ENDS, now=NOW)
    assert got == "ax-1" and fake.exchanges == 1
    with db.reading(engine) as session:
        assert repo.token_from_request(session, version, "m-01", "rq-2") is None
        assert repo.current_token(session, version, "m-01").id == first
    assert vault.access_for(version, "m-01", NOW) == "ax-1"


@pytest.mark.parametrize("failure,raised", [
    (lslogin.TokenRejected("invalid_token"), tokens.NoToken),
    (lslogin.Unavailable("down"), lslogin.Unavailable)], ids=["refused", "down"])
def test_an_exchange_that_fails_keeps_nothing(node, failure, raised):
    engine, made, fake, version, vault = node

    def fails(access_token):
        raise failure

    fake.exchange = fails
    with pytest.raises(raised):
        exchange(vault, version)
    with db.reading(engine) as session:
        assert repo.token_from_request(session, version, "m-01", "rq-1") is None


def test_a_token_that_cannot_be_kept_is_given_back(node, monkeypatch):
    engine, made, fake, version, vault = node

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(repo, "add_member_token", broken)
    with pytest.raises(OSError):
        exchange(vault, version)
    assert fake.exchanges == 1 and fake.revoked and not fake.valid


def test_a_token_for_someone_else_is_rejected_and_revoked(node):
    engine, made, fake, version, vault = node
    fake.sub = "bruno@example.org"
    with pytest.raises(tokens.NoToken):
        exchange(vault, version)
    with db.reading(engine) as session:
        refused = repo.token_from_request(session, version, "m-01", "rq-1")
    assert (refused.state, refused.error, refused.token) == ("rejected", "wrong_member", None)
    assert fake.revoked and not fake.valid


def test_a_requests_token_is_exchanged_once(node):
    engine, made, fake, version, vault = node
    fake.sub = "bruno@example.org"
    with pytest.raises(tokens.NoToken):
        exchange(vault, version)
    fake.sub = ANA
    with pytest.raises(tokens.NoToken, match="exchanged already"):
        exchange(vault, version)
    assert fake.exchanges == 1


def test_two_requests_at_once_make_one_exchange(node):
    engine, made, fake, version, vault = node
    fake.gate = threading.Event()
    got = []

    def request(request_id):
        got.append(vault.exchange_for(version, "m-01", ls_aai_id=ANA, request_id=request_id,
                                      access_token=f"at-of-{request_id}", ends_at=ENDS,
                                      now=NOW))

    threads = [threading.Thread(target=request, args=(f"rq-{n}",)) for n in (1, 2)]
    for thread in threads:
        thread.start()
    fake.gate.set()
    for thread in threads:
        thread.join()
    assert got == ["ax-1", "ax-1"] and fake.exchanges == 1 and fake.refreshes == 0


def test_two_threads_make_one_renewal(node):
    engine, made, fake, version, vault = node
    exchange(vault, version)
    vault._access.clear()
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


def test_a_copy_renewed_elsewhere_rejects_it_and_the_next_request_exchanges_again(node, tmp_path):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version, "rq-1")
    fake.refresh(_held(made, engine, token_id))       # someone with a copy renews first
    vault._access.clear()
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW + timedelta(days=1))
    rejected = row(engine, token_id)
    assert (rejected.state, rejected.error, rejected.token) == ("rejected", "invalid_token", None)
    assert '"event":"node.token.rejected"' in (tmp_path / "audit.jsonl").read_text()
    again = exchange(vault, version, "rq-2", access="fresh-at", now=NOW + timedelta(days=1))
    assert row(engine, again).state == "active" and fake.exchanges == 2
    assert vault.access_for(version, "m-01", NOW + timedelta(days=1)) == "ax-2"


def test_an_interrupted_renewal_says_so_when_it_is_refused(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version)
    fake.valid.clear()                     # the rotated token died with the crash
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).claimed_at = NOW
    vault._access.clear()
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW + timedelta(hours=1))
    assert row(engine, token_id).error == "renewal_interrupted"


def test_an_outage_keeps_the_token(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version)
    vault._access.clear()

    def down(token):
        raise lslogin.Unavailable("down")

    fake.rotate = down
    with pytest.raises(lslogin.Unavailable):
        vault.access_for(version, "m-01", NOW)
    kept = row(engine, token_id)
    assert (kept.state, kept.claimed_at, kept.token is not None) == ("active", None, True)


def test_the_sweep_renews_old_tokens_and_leaves_fresh_ones(node):
    engine, made, fake, version, vault = node
    exchange(vault, version)
    vault.sweep(NOW + timedelta(days=1))
    assert fake.refreshes == 0
    vault._access.clear()
    vault.sweep(NOW + timedelta(seconds=tokens.RENEW_EVERY))
    assert fake.refreshes == 1


def test_the_sweep_revokes_at_ends_at(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version, ends_at=NOW + timedelta(days=2))
    vault.sweep(NOW)
    vault.sweep(NOW + timedelta(days=2))
    ended = row(engine, token_id)
    assert (ended.state, ended.error, ended.token) == ("revoked", "ends_at", None)
    assert fake.revoked and not fake.valid
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "m-01", NOW + timedelta(days=2))


def test_a_revocation_ls_login_cannot_take_now_is_tried_again(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version, ends_at=NOW + timedelta(days=2))
    real = fake.revoke

    def down(token):
        raise lslogin.Unavailable("down")

    fake.revoke = down
    vault.sweep(NOW + timedelta(days=2))
    assert row(engine, token_id).state == "active"
    fake.revoke = real
    vault.sweep(NOW + timedelta(days=2, minutes=1))
    assert row(engine, token_id).state == "revoked" and not fake.valid


def test_a_newer_token_replaces_an_older_one(node):
    engine, made, fake, version, vault = node
    old = exchange(vault, version, "rq-1")
    with db.writing(engine) as session:    # two live ones, as a crash between them leaves
        new = repo.add_member_token(
            session, study_version_id=version, member="m-01", ls_aai_id=ANA,
            request_id="rq-2", token=age.encrypt(age.recipient(made), fake.issue().encode()),
            ends_at=ENDS, now=NOW).id
    vault.sweep(NOW + timedelta(minutes=1))
    assert (row(engine, old).state, row(engine, old).error) == ("revoked", "replaced")
    assert row(engine, new).state == "active"


def test_the_same_request_cannot_be_stored_twice(node):
    engine, made, fake, version, vault = node
    exchange(vault, version, "rq-1")
    with db.writing(engine) as session, pytest.raises(Conflict, match="rq-1"):
        repo.add_member_token(session, study_version_id=version, member="m-01",
                              ls_aai_id=ANA, request_id="rq-1", token=b"x", ends_at=ENDS,
                              now=NOW)


# A version that can no longer run gives its tokens back, once no undo can reopen it.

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
    token_id = exchange(vault, version)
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
    token_id = exchange(vault, version)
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
    token_id = exchange(vault, waiting)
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
    token_id = exchange(vault, newer)
    vault.sweep(NOW)
    assert row(engine, token_id).state == "active"


@pytest.mark.parametrize("failure", [
    lslogin.Unavailable("LS Login's keys could not be found"),
    lslogin.Unavailable("LS Login UserInfo: URLError"),
    lslogin.Unavailable("LS Login returned no access token"),
], ids=["keys", "userinfo", "no access token"])
def test_an_exchanged_token_is_kept_when_it_cannot_be_checked_yet(node, failure):
    engine, made, fake, version, vault = node
    fake.identify_failure = failure
    with pytest.raises(lslogin.Unavailable):
        exchange(vault, version)
    with db.reading(engine) as session:
        token_id = repo.token_from_request(session, version, "m-01", "rq-1").id
    kept = row(engine, token_id)
    assert (kept.state, kept.claimed_at, kept.error) == ("new", None, None)
    exchanged = _held(made, engine, token_id)
    assert exchanged in fake.valid
    fake.identify_failure = None
    assert vault.access_for(version, "m-01", NOW + timedelta(minutes=1)) == "at-1"
    assert fake.rotated_with == [exchanged] and fake.exchanges == 1
    assert row(engine, token_id).state == "active"


def test_the_sweep_checks_a_token_kept_unchecked(node):
    engine, made, fake, version, vault = node
    fake.identify_failure = lslogin.Unavailable("down")
    with pytest.raises(lslogin.Unavailable):
        exchange(vault, version)
    fake.identify_failure = None
    vault.sweep(NOW + timedelta(minutes=1))
    with db.reading(engine) as session:
        assert repo.current_token(session, version, "m-01").state == "active"


@pytest.mark.parametrize("renewed", [False, True], ids=["exchanged", "renewed"])
def test_an_id_token_that_does_not_verify_gives_the_token_back(node, renewed):
    engine, made, fake, version, vault = node
    if renewed:
        token_id = exchange(vault, version)
        vault._access.clear()
    fake.identify_failure = lslogin.TokenRejected("id_token_invalid")
    with pytest.raises(tokens.NoToken):
        if renewed:
            vault.access_for(version, "m-01", NOW)
        else:
            exchange(vault, version)
    with db.reading(engine) as session:
        rejected = repo.token_from_request(session, version, "m-01", "rq-1")
    assert (rejected.state, rejected.error, rejected.token) == ("rejected", "id_token_invalid", None)
    assert fake.revoked and not fake.valid


def test_a_renewal_under_way_elsewhere_is_waited_for(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version)
    vault._access.clear()
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).claimed_at = NOW - timedelta(
            seconds=tokens.CLAIM_SECONDS - 1)
    with pytest.raises(lslogin.Unavailable, match="being renewed"):
        vault.access_for(version, "m-01", NOW)
    assert fake.refreshes == 0
    assert row(engine, token_id).claimed_at is not None


def test_a_claim_past_its_time_is_taken_over(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version)
    vault._access.clear()
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).claimed_at = NOW - timedelta(
            seconds=tokens.CLAIM_SECONDS)
    assert vault.access_for(version, "m-01", NOW) == "at-1"
    assert row(engine, token_id).state == "active"


def test_a_token_that_does_not_open_is_rejected(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version)
    vault._access.clear()
    with db.writing(engine) as session:
        repo.get_member_token(session, token_id).token = age.encrypt(
            age.recipient(keys.generate()), fake.issue().encode())     # another node's key
    with pytest.raises(tokens.NoToken, match="open"):
        vault.access_for(version, "m-01", NOW)
    assert row(engine, token_id).error == "cannot_open" and fake.refreshes == 0


def test_an_access_token_is_reused_only_while_it_has_long_enough(node, monkeypatch):
    engine, made, fake, version, vault = node
    clock = [1000.0]
    monkeypatch.setattr(tokens.time, "monotonic", lambda: clock[0])
    exchange(vault, version)
    assert vault.access_for(version, "m-01", NOW) == "ax-1"
    clock[0] += 3600 - 200                  # 200 s left
    assert vault.access_for(version, "m-01", NOW) == "ax-1"
    assert vault.access_for(version, "m-01", NOW, valid_for=300) == "at-1"
    clock[0] += 3600 - 59                   # under the default margin
    assert vault.access_for(version, "m-01", NOW) == "at-2"


def test_the_renewal_interval_is_checked(monkeypatch):
    monkeypatch.setenv("BIOCHEF_TOKEN_RENEW_EVERY", str(31 * 24 * 3600))
    with pytest.raises(ValueError, match="31 days"):
        tokens._renew_every()
    monkeypatch.setenv("BIOCHEF_TOKEN_RENEW_EVERY", "86400")
    assert tokens._renew_every() == 86400


@pytest.mark.parametrize("mode", ["none", "request"])
def test_only_a_node_in_own_has_a_vault(tmp_path, monkeypatch, mode):
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_ISSUER", raising=False)
    assert tokens.Vault.from_settings(object(), keys.generate(), mode) is None


def test_a_vault_needs_the_nodes_own_client(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", "https://login.example.org/oidc/")
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_CLIENT_ID", raising=False)
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", raising=False)
    with pytest.raises(ValueError, match="BIOCHEF_LS_LOGIN_CLIENT_ID"):
        tokens.Vault.from_settings(object(), keys.generate(), "own")
    secret = tmp_path / "secret"
    secret.write_text("s3cret\n")
    secret.chmod(0o600)
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_ID", "node-adele")
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", str(secret))
    vault = tokens.Vault.from_settings(object(), keys.generate(), "own")
    assert vault.client.confidential and vault.renew_every == tokens.RENEW_EVERY


def test_the_sweep_revokes_at_an_earlier_end_its_proposer_signed(node):
    engine, made, fake, version, vault = node
    token_id = exchange(vault, version, ends_at=NOW + timedelta(days=90))
    with db.writing(engine) as session:
        repo.put_study_end(session, study_id="st-01", version=1,
                           ends_at=NOW + timedelta(days=2), at=NOW, raw=b"{}")
    vault.sweep(NOW + timedelta(days=1))
    assert row(engine, token_id).state != "revoked"
    vault.sweep(NOW + timedelta(days=2))
    ended = row(engine, token_id)
    assert (ended.state, ended.error, ended.token) == ("revoked", "ends_at", None)

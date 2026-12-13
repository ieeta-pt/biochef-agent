"""node/intake.py: study versions, acceptances and workflows as coordinator#9 shapes them,
and the REMS applications the tick files for them."""

import base64
import hashlib
import json
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from node import age, intake, keys, rems
from node.decisions import canonical
from store import db, repo
from store.states import BindingSource
from tests.store_support import NOW, fresh_database

NODE = "biodata-pt"


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Member:
    def __init__(self, member, sub):
        self.member, self.sub = member, sub
        self.key = ec.generate_private_key(ec.SECP256R1())
        numbers = self.key.public_key().public_numbers()
        self.jwk = {"crv": "P-256", "kty": "EC", "x": b64(numbers.x.to_bytes(32, "big")),
                    "y": b64(numbers.y.to_bytes(32, "big"))}

    def entry(self):
        return {"member": self.member, "ls_aai_id": self.sub, "signing_key": self.jwk,
                "result_key": age.recipient(keys.generate()), "binding_token": "eyJ"}

    def sign(self, document):
        der = self.key.sign(canonical(document), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        return document | {"signature": {"alg": "ES256",
                                         "sig": b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))}}


ANA, BRUNO = Member("m-01", "ana@example.org"), Member("m-02", "bruno@example.org")
RESULTS_ONLY = {"member": "m-03", "result_key": age.recipient(keys.generate())}
ENTRIES = [ANA.entry(), BRUNO.entry(), RESULTS_ONLY]


def study(node_keys, **changes):
    document = {
        "study_id": "st-01", "version": 1, "goal": "Read counts",
        "members": ENTRIES,
        "nodes": [{"node": NODE, "encryption_key": age.fingerprint(age.recipient(node_keys)),
                   "datasets": ["demo-reads"]}],
        "output_rules": {"aggregates_only": False, "min_count": 1, "types": ["tsv"],
                         "max_bytes": 1000},
        "result_recipients": "submitter", "ends_at": "2027-06-30T00:00:00Z",
        "proposer": "m-01"} | changes
    return document


def raw(document):
    return canonical(document)


@pytest.fixture
def node(tmp_path):
    _, engine = fresh_database(tmp_path)
    return engine, keys.generate()


def receive(engine, node_keys, document):
    with db.writing(engine) as session:
        return intake.receive_study(session, raw(document), node=NODE, keys=node_keys, now=NOW)


def test_a_signed_study_naming_this_nodes_key_is_stored(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    unsigned = study(node_keys)
    assert row.digest == "sha256:" + hashlib.sha256(canonical(unsigned)).hexdigest()
    assert row.members == [{"member": "m-01", "runs_jobs": True},
                           {"member": "m-02", "runs_jobs": True},
                           {"member": "m-03", "runs_jobs": False}]
    assert row.datasets == ["demo-reads"] and row.ends_at.year == 2027
    with db.reading(engine) as session:
        assert {k.member for k in repo.member_keys(session, row.id)} == {"m-01", "m-02"}


@pytest.mark.parametrize(("document", "message"), [
    (lambda k: BRUNO.sign(study(k)), "signature"),
    (lambda k: ANA.sign(study(k, proposer="m-03")), "proposer"),
    (lambda k: ANA.sign(study(keys.generate())), "another encryption key"),
    (lambda k: ANA.sign(study(k, nodes=[{"node": "ifb-fr", "encryption_key": "x"}])), "name"),
    (lambda k: ANA.sign(study(k, ends_at="2027-06-30T00:00:00")), "ends_at"),
    (lambda k: ANA.sign(study(k, result_recipients="all_members")), "result_recipients"),
    (lambda k: ANA.sign(study(k, result_recipients=None)), "result_recipients"),
], ids=["not the proposer", "result-only proposer", "other key", "other node", "no zone",
        "all members", "null recipients"])
def test_a_study_that_fails_a_check_is_not_stored(node, document, message):
    engine, node_keys = node
    with pytest.raises(intake.IntakeError, match=message):
        receive(engine, node_keys, document(node_keys))


def test_a_study_without_result_recipients_is_for_the_submitter(node):
    # The coordinator's default (biochef-coordinator#9 StudyVersion).
    engine, node_keys = node
    document = study(node_keys)
    del document["result_recipients"]
    assert receive(engine, node_keys, ANA.sign(document)).version == 1


def acceptance(row, member, at="2026-11-29T10:00:00Z", **extra):
    return raw(member.sign({"study_id": "st-01", "version": 1, "digest": row.digest,
                            "member": member.member, "at": at, **extra}))


def accepted_by(engine, row, member):
    with db.reading(engine) as session:
        return repo.acceptance_of(session, row.id, member.member)


def test_an_acceptance_is_stored_and_carries_no_token(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    with db.writing(engine) as session:
        assert intake.receive_acceptance(session, acceptance(row, BRUNO), now=NOW) is not None
    stored = accepted_by(engine, row, BRUNO)
    assert stored.received_at == NOW and stored.rems_application_id is None
    with db.reading(engine) as session:
        assert repo.current_token(session, row.id, BRUNO.member) is None


def test_an_acceptance_signed_by_someone_else_is_refused(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    forged = raw(ANA.sign({"study_id": "st-01", "version": 1, "digest": row.digest,
                           "member": "m-02", "at": "2026-11-29T10:00:00Z"}))
    with db.writing(engine) as session, pytest.raises(intake.IntakeError, match="signature"):
        intake.receive_acceptance(session, forged)
    assert accepted_by(engine, row, BRUNO) is None


@pytest.mark.parametrize(("extra", "match"), [
    ({"licenses": {f"node-{n:02}": [] for n in range(intake.MAX_NODES + 1)}}, "nodes"),
    ({"sealed_tokens": {f"node-{n:02}": "sha256:x" for n in range(intake.MAX_NODES + 1)}},
     "nodes"),
    ({"licenses": {"n" * (intake.MAX_ID_CHARS + 1): []}}, "too long"),
    ({"licenses": {"biodata-pt": list(range(intake.MAX_LICENSES + 1))}}, "licenses"),
    ({"licenses": {"biodata-pt": "all"}}, "licenses"),
    ({"licenses": ["biodata-pt"]}, "nodes")],
    ids=["licenses for 65 nodes", "sealed tokens for 65 nodes", "a node too long",
         "33 licenses", "licenses not a list", "not per node"])
def test_an_acceptance_above_the_coordinators_limits_is_refused(node, extra, match):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    with db.writing(engine) as session, pytest.raises(intake.IntakeError, match=match):
        intake.receive_acceptance(session, acceptance(row, BRUNO, **extra))
    assert accepted_by(engine, row, BRUNO) is None


def test_an_acceptance_at_the_limits_is_stored(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    at_most = {f"node-{n:02}": [] for n in range(intake.MAX_NODES - 1)}
    at_most["n" * intake.MAX_ID_CHARS] = list(range(intake.MAX_LICENSES))
    with db.writing(engine) as session:
        assert intake.receive_acceptance(session, acceptance(row, BRUNO, licenses=at_most))


@pytest.mark.parametrize("member", ["", "m" * (intake.MAX_ID_CHARS + 1), 7])
def test_an_acceptance_with_no_member_or_one_too_long_is_refused(node, member):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    document = raw(BRUNO.sign({"study_id": "st-01", "version": 1, "digest": row.digest,
                               "member": member, "at": "2026-11-29T10:00:00Z"}))
    with db.writing(engine) as session, pytest.raises(intake.IntakeError,
                                                      match="member is missing or too long"):
        intake.receive_acceptance(session, document)


def test_an_acceptance_of_another_digest_is_refused(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    other = raw(ANA.sign({"study_id": "st-01", "version": 1, "digest": "sha256:" + "0" * 64,
                          "member": ANA.member, "at": "2026-11-29T10:00:00Z"}))
    with db.writing(engine) as session, pytest.raises(intake.IntakeError, match="held here"):
        intake.receive_acceptance(session, other)
    assert row.digest != "sha256:" + "0" * 64 and accepted_by(engine, row, ANA) is None


def test_an_acceptance_by_a_member_who_does_not_run_jobs_is_refused(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    results_only = Member("m-03", "carla@example.org")
    with db.writing(engine) as session, pytest.raises(intake.IntakeError, match="runs jobs"):
        intake.receive_acceptance(session, acceptance(row, results_only))


def test_the_licenses_an_acceptance_names_are_signed_with_it(node):
    # biochef-coordinator#9: per node, the REMS licenses the member was shown.
    import json
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    signed = acceptance(row, BRUNO,
                        licenses={NODE: [{"id": 1, "digest": "sha256:" + "ab" * 32}]})
    with db.writing(engine) as session:
        assert intake.receive_acceptance(session, signed, now=NOW) is not None
    widened = json.loads(signed)
    widened["licenses"][NODE].append({"id": 2, "digest": "sha256:" + "cd" * 32})
    widened["at"] = "2026-11-29T11:00:00Z"
    with db.writing(engine) as session, pytest.raises(intake.IntakeError, match="signature"):
        intake.receive_acceptance(session, json.dumps(widened).encode(), now=NOW)


def test_an_older_acceptance_is_ignored_and_a_newer_one_replaces_it(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    kept = []
    for at in ["2026-11-29T12:00:00Z", "2026-11-29T10:00:00Z", "2026-11-30T10:00:00Z"]:
        with db.writing(engine) as session:
            kept.append(intake.receive_acceptance(session, acceptance(row, ANA, at),
                                                  now=NOW) is not None)
    assert kept == [True, False, True]
    assert accepted_by(engine, row, ANA).at.isoformat().startswith("2026-11-30T10:00")


def test_a_workflow_is_stored_by_its_digest(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    workflow = {"nodes": [{"id": "count", "type": "workflowNode",
                           "data": {"repo": "biochef-plugins-seqkit.stats@sha256:ab",
                                    "paramValues": {}}}], "edges": []}
    with db.writing(engine) as session:
        stored = intake.receive_workflow(session, raw(workflow), study_id="st-01", version=1)
    assert stored.digest == "sha256:" + hashlib.sha256(canonical(workflow)).hexdigest()
    assert stored.steps[0]["digest"] == "sha256:ab"
    assert stored.study_version_id == row.id


class FakeRems:
    def __init__(self, state="application.state/submitted"):
        self.applied, self.state_now, self.down = [], state, False

    def ensure_user(self, sub, name, email):
        if self.down:
            raise rems.Unavailable("down")

    def apply(self, sub, resids, digest, summary, study_bytes):
        self.applied.append((sub, resids, digest))
        self.attached, self.summary = study_bytes, summary
        return 6 + len(self.applied)

    def state(self, sub, app_id):
        return self.state_now


def ready(engine, node_keys):
    """Ana's study, accepted, her identity verified."""
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="demo-reads", source=BindingSource.CONFIG,
                          type="sda",
                          location="urn:biochef:demo-reads", bound_by="config",
                          visa_value="urn:biochef:demo-reads")
    accepted(engine, row, ANA)
    return row


def accepted(engine, row, member):
    """`member` verified and accepted in the version `row`. No token: none is needed."""
    with db.writing(engine) as session:
        repo.mark_identity_verified(session, row.id, member.member, {"sub": member.sub})
        repo.put_acceptance(session, study_version_id=row.id, member=member.member, at=NOW,
                            raw=b"{}", now=NOW)


def test_the_tick_files_the_application_in_the_members_name_and_polls_it(node):
    engine, node_keys = node
    row = ready(engine, node_keys)
    fake = FakeRems()
    step = intake.Intake(engine, rems=fake)
    step.advance(NOW)
    assert fake.applied == [("ana@example.org", ["urn:biochef:demo-reads"], row.digest)]
    fake.state_now = "application.state/approved"
    step.advance(NOW + timedelta(seconds=10))
    with db.reading(engine) as session:
        assert not repo.rems_approved(session, repo.get_study_version(session, row.id))
    step.advance(NOW + timedelta(seconds=intake.REMS_POLL_SECONDS))
    with db.reading(engine) as session:
        assert repo.rems_approved(session, repo.get_study_version(session, row.id))
    assert len(fake.applied) == 1


def test_no_application_before_the_member_accepts(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="demo-reads", source=BindingSource.CONFIG,
                          type="sda", location="urn:biochef:demo-reads", bound_by="config",
                          visa_value="urn:biochef:demo-reads")
        repo.mark_identity_verified(session, row.id, ANA.member, {"sub": ANA.sub})
    fake = FakeRems()
    intake.Intake(engine, rems=fake).advance(NOW)
    assert fake.applied == []


def test_the_intake_checks_identities_with_an_issuer_and_needs_no_vault(tmp_path, monkeypatch):
    monkeypatch.delenv("BIOCHEF_REMS_URL", raising=False)
    monkeypatch.delenv("BIOCHEF_LS_LOGIN_ISSUER", raising=False)
    assert intake.Intake.from_settings(object()).verifier is None
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", "https://login.example.org/oidc/")
    monkeypatch.setenv("BIOCHEF_EDITOR_CLIENT_ID", "editor")
    made = intake.Intake.from_settings(object())
    assert made.verifier.issuer == "https://login.example.org/oidc/" and made.rems is None


def test_an_unexpected_error_checking_one_member_leaves_the_others_checked(node, monkeypatch,
                                                                         caplog):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))

    def check(key, verifier):
        if key.member == ANA.member:
            raise TypeError("not what a token looks like")
        return {"sub": key.ls_aai_id}

    monkeypatch.setattr(intake.identity, "check_token", check)
    step = intake.Intake(engine, verifier=object())
    step.advance(NOW)
    with db.reading(engine) as session:
        found = {key.member: key for key in repo.member_keys(session, row.id)}
        ana, bruno = found[ANA.member], found[BRUNO.member]
        assert bruno.identity_verified
        assert not ana.identity_verified and ana.identity_error is None, "unchecked, not refused"
        assert [key.member for key in repo.unchecked_member_keys(session)] == [ANA.member]
    assert "the identity check of m-01" in caplog.text


def test_no_application_for_a_member_whose_identity_is_not_verified(node):
    engine, node_keys = node
    row = ready(engine, node_keys)
    with db.writing(engine) as session:
        repo.mark_identity_failed(session, row.id, ANA.member, "expired")
    fake = FakeRems()
    intake.Intake(engine, rems=fake).advance(NOW)
    assert fake.applied == []


def test_no_application_while_a_dataset_has_no_visa_value(node):
    engine, node_keys = node
    row = receive(engine, node_keys, ANA.sign(study(node_keys)))
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="demo-reads", source=BindingSource.CONFIG,
                          type="sda", location="urn:biochef:demo-reads", bound_by="config")
    accepted(engine, row, ANA)
    fake = FakeRems()
    intake.Intake(engine, rems=fake).advance(NOW)
    assert fake.applied == []


def test_a_rems_outage_is_retried_on_the_next_tick(node):
    engine, node_keys = node
    row = ready(engine, node_keys)
    fake = FakeRems()
    fake.down = True
    intake.Intake(engine, rems=fake).advance(NOW)
    with db.reading(engine) as session:
        assert repo.acceptance_of(session, row.id, "m-01").rems_application_id is None
    fake.down = False
    intake.Intake(engine, rems=fake).advance(NOW + timedelta(seconds=10))
    with db.reading(engine) as session:
        assert repo.acceptance_of(session, row.id, "m-01").rems_application_id is None
    intake.Intake(engine, rems=fake).advance(NOW + timedelta(seconds=intake.REMS_POLL_SECONDS))
    with db.reading(engine) as session:
        assert repo.acceptance_of(session, row.id, "m-01").rems_application_id == 7


def test_an_approved_application_is_still_read_so_a_close_in_rems_shows(node):
    engine, node_keys = node
    row = ready(engine, node_keys)
    fake = FakeRems(state="application.state/approved")
    step = intake.Intake(engine, rems=fake)
    step.advance(NOW)
    fake.state_now = "application.state/closed"
    step.advance(NOW + timedelta(seconds=intake.REMS_POLL_SECONDS))
    with db.reading(engine) as session:
        assert repo.acceptance_of(session, row.id, "m-01").rems_state == fake.state_now
        assert repo.acceptances_for_rems(session) == []


def test_the_dac_reads_the_study_without_tokens_or_keys(node):
    engine, node_keys = node
    row = ready(engine, node_keys)
    fake = FakeRems()
    intake.Intake(engine, rems=fake).advance(NOW)
    view = json.loads(fake.attached)
    assert b"binding_token" not in fake.attached and b"signing_key" not in fake.attached
    assert view["digest"] == row.digest and view["goal"] == "Read counts"
    assert [m["runs_jobs"] for m in view["members"]] == [True, True, False]


def test_an_application_whose_state_cannot_be_read_is_kept_and_audited_once(node, tmp_path,
                                                                           monkeypatch):
    engine, node_keys = node
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(trail))
    row = ready(engine, node_keys)

    class StateDown(FakeRems):
        def state(self, sub, app_id):
            raise rems.Unavailable("down")

    fake = StateDown()
    step = intake.Intake(engine, rems=fake)
    step.advance(NOW)
    step.advance(NOW + timedelta(seconds=intake.REMS_POLL_SECONDS))
    with db.reading(engine) as session:
        assert repo.acceptance_of(session, row.id, "m-01").rems_application_id == 7
    assert len(fake.applied) == 1
    assert trail.read_text().count('"event":"node.rems.applied"') == 1


def test_the_dac_is_told_when_the_study_ends(node):
    engine, node_keys = node
    row = ready(engine, node_keys)
    fake = FakeRems()
    intake.Intake(engine, rems=fake).advance(NOW)
    assert fake.summary == ("st-01 v1: Read counts\n"
                            "The study ends 2027-06-30T00:00:00Z: "
                            "set the entitlement's end to it when approving.")
    assert "Still open" not in fake.summary


def version_two(engine, node_keys, first):
    second = receive(engine, node_keys, ANA.sign(study(node_keys, version=2,
                                                       previous_digest=first.digest)))
    accepted(engine, second, ANA)
    return second


def test_a_new_version_lists_the_members_older_applications_still_open(node):
    engine, node_keys = node
    first = ready(engine, node_keys)
    fake = FakeRems(state="application.state/approved")
    step = intake.Intake(engine, rems=fake)
    step.advance(NOW)
    version_two(engine, node_keys, first)
    step.advance(NOW + timedelta(seconds=intake.REMS_POLL_SECONDS))
    assert len(fake.applied) == 2
    assert fake.summary.startswith("st-01 v2: Read counts\n")
    assert fake.summary.endswith(
        "\nStill open for this member: 7 (v1, approved). Close them when approving this one.")


@pytest.mark.parametrize("state", ["application.state/closed", "application.state/rejected",
                                   "application.state/revoked", "application.state/draft"])
def test_an_older_application_rems_ended_or_left_a_draft_is_not_listed(node, state):
    engine, node_keys = node
    first = ready(engine, node_keys)
    fake = FakeRems(state=state)
    step = intake.Intake(engine, rems=fake)
    step.advance(NOW)
    version_two(engine, node_keys, first)
    step.advance(NOW + timedelta(seconds=intake.REMS_POLL_SECONDS))
    assert len(fake.applied) == 2 and "Still open" not in fake.summary


def test_only_the_members_own_older_applications_are_listed(node):
    engine, node_keys = node
    first = ready(engine, node_keys)
    accepted(engine, first, BRUNO)
    second = version_two(engine, node_keys, first)
    with db.writing(engine) as session:
        for member, app_id in (("m-01", 7), ("m-02", 8)):
            row = repo.acceptance_of(session, first.id, member)
            row.rems_application_id, row.rems_state = app_id, "application.state/submitted"
        row = repo.acceptance_of(session, second.id, "m-01")
        row.rems_application_id, row.rems_state = 9, "application.state/submitted"
    with db.reading(engine) as session:
        assert repo.open_applications_before(session, second, "m-01") == [
            (1, 7, "application.state/submitted")]
        assert repo.open_applications_before(session, second, "m-02") == [
            (1, 8, "application.state/submitted")]
        assert repo.open_applications_before(session, first, "m-01") == []


def test_an_older_application_whose_state_was_never_read_is_listed_as_such(node):
    engine, node_keys = node
    first = ready(engine, node_keys)
    second = version_two(engine, node_keys, first)
    with db.writing(engine) as session:
        repo.acceptance_of(session, first.id, "m-01").rems_application_id = 7
    with db.reading(engine) as session:
        older = repo.open_applications_before(session, second, "m-01")
    assert older == [(1, 7, None)]
    assert "7 (v1, state not read)" in intake.dac_note(second, older)

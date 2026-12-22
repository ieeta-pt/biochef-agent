"""node/request_path.py: check 10 with what the node fetched, then a run with the inputs."""

import hashlib
from datetime import timedelta

import pytest

from datasource import DataSourceError
from node import age, lslogin, rems, request_path, tokens
from node.request_path import Fetched, RequestPath, match_inputs
from store import db, repo
from tests.fixtures.federation import signed_request, workflow_digest
from tests.store_support import NOW
from tests.test_node_verify import (KEYS, LS_AAI, MEMBER, NODE, RECIPIENT, REQUIRED, VALUE,
                                    VISAS, engine)  # noqa: F401

ONE_INPUT = {"nodes": [{"id": "reads", "type": "inputWorkflowNode"},
                       {"id": "qc", "type": "workflowNode",
                        "data": {"repo": "biochef/x@sha256:ab", "paramValues": {}}}],
             "edges": [{"source": "reads", "sourceHandle": "out", "target": "qc",
                        "targetHandle": "in"}]}


class FakeNodeClient:
    """The vault's LS Login client: only what the Node screen reads of it."""

    def __init__(self):
        self.client_answer = None


class FakeVault:
    """The node's own tokens (`own`): none held until a request's token is exchanged.

    `refuse_client` is LS Login refusing the node's own client, not the token.
    """

    def __init__(self, token=None, refuse=False, refuse_client=False):
        self.token, self.refuse, self.asked, self.exchanged = token, refuse, [], []
        self.refuse_client, self.client = refuse_client, FakeNodeClient()

    def access_for(self, version_id, member, now=None, *, valid_for=tokens.ACCESS_MARGIN):
        self.asked.append((member, valid_for))
        if self.token is None:
            raise tokens.NoToken("none")
        return self.token

    def exchange_for(self, version_id, member, *, ls_aai_id, request_id, access_token,
                     ends_at, now=None):
        self.exchanged.append((member, ls_aai_id, request_id, access_token))
        if self.refuse_client:
            self.client.client_answer = "invalid_client"
            raise lslogin.ClientRejected("invalid_client")
        self.client.client_answer = lslogin.CLIENT_ACCEPTED
        if self.refuse:
            raise tokens.NoToken("LS Login refused it")
        self.token = "own-SECRET"
        return self.token


class FakeLsLogin:
    def __init__(self, visas, sub=LS_AAI):
        self.visas, self.sub, self.asked, self.refused = visas, sub, [], set()

    def member(self, token):
        self.asked.append(token)
        if token in self.refused:
            raise lslogin.TokenRejected("invalid_token")
        return self.sub, self.visas

    def passport(self, token):
        return self.member(token)[1]


class FakeRems:
    """`state` is the member's application as REMS has it now, which can be newer
    than the one the intake last read (rems_application)."""

    def __init__(self, entitled=True, state="application.state/approved"):
        self.entitled_now, self.asked = entitled, []
        self.state_now, self.states_read = state, []

    def state(self, sub, app_id):
        self.states_read.append((sub, app_id))
        if self.state_now is None:
            raise rems.Unavailable("down")
        return self.state_now

    def entitled(self, sub, resid):
        self.asked.append((sub, resid))
        return self.entitled_now


@pytest.fixture
def data(engine, tmp_path):  # noqa: F811
    folder = tmp_path / "root" / "x"
    folder.mkdir(parents=True)
    (folder / "reads.fastq").write_text("@r\nACGT\n+\nIIII\n")
    _approve_one_input(engine)
    rems_application(engine, "application.state/approved")
    return str(tmp_path / "root")


def rems_application(engine, state):  # noqa: F811
    """The member's own REMS application for study st v1, as the intake last read it."""
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st", 1)
        row = repo.acceptance_of(session, version.id, "m-01") or repo.put_acceptance(
            session, study_version_id=version.id, member="m-01", at=NOW, raw=b"{}", now=NOW)
        row.rems_application_id, row.rems_state = 7, state


def path(engine, data, *, mode="request", vault=None, visas=None, rems=None,  # noqa: F811
         client=None):
    started = []

    def start(request_id, workflow, inputs, sources, **task):
        started.append((request_id, workflow, inputs, sources))
        made.task_given.append(task)
        return "run-1"

    if mode == "none":
        client = None
    elif client is None:
        client = FakeLsLogin([VISAS.visa()] if visas is None else visas)
    made = RequestPath(engine, KEYS, node=NODE, mode=mode,
                       vault=(vault or FakeVault()) if mode == "own" else vault,
                       client=client, rems=rems or FakeRems(),
                       visa_check=None if mode == "none" else REQUIRED, start=start,
                       local_root=data)
    made.started = started
    made.task_given = []
    return made


def sealed(token=b"at-SECRET", recipient=RECIPIENT):
    return age.encrypt(recipient, token)


def digest_of(ciphertext):
    return "sha256:" + hashlib.sha256(ciphertext).hexdigest()


def deliver(engine, *, token=b"at-SECRET", ciphertext=None, token_digest=None,  # noqa: F811
            **fields):
    """A request with the member's access token sealed beside it, whose digest they sign.

    `token=None` for a request with no token, as for a node in `none`.
    """
    from node import requests
    fields.setdefault("digest", workflow_digest(ONE_INPUT))
    if ciphertext is None and token is not None:
        ciphertext = sealed(token)
    if token_digest is None and ciphertext is not None:
        token_digest = digest_of(ciphertext)
    raw = signed_request(MEMBER, RECIPIENT, now=NOW, workflow=ONE_INPUT,
                         token_digest=token_digest, **fields)
    with db.writing(engine) as session:
        requests.receive(session, raw, now=NOW, sealed_token=ciphertext)


def sealed_token_of(engine, request_id="req_1"):  # noqa: F811
    with db.reading(engine) as session:
        return repo.get_request(session, request_id).sealed_token


def verdict(engine, request_id="req_1"):  # noqa: F811
    with db.reading(engine) as session:
        row = repo.get_request(session, request_id)
        return row.verdict, row.failed_check, row.run_id


def test_an_entitled_member_with_a_fresh_visa_gets_a_run_with_the_dataset_file(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")
    request_id, workflow, inputs, sources = step.started[0]
    assert workflow == ONE_INPUT
    assert [(source, slot) for source, slot, _ in inputs] == [("request", "reads-out")]
    assert inputs[0][2][1].endswith("/x/reads.fastq")
    assert step.client.asked == ["at-SECRET"] and step.rems.asked == [(LS_AAI, VALUE)]


def test_the_visas_in_the_payload_count_for_nothing(engine, data):  # noqa: F811
    deliver(engine, visas=[VISAS.visa()])
    step = path(engine, data, visas=[])
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing")
    assert step.started == []


def test_an_entitlement_revoked_in_rems_is_access_revoked(engine, data):  # noqa: F811
    deliver(engine)
    path(engine, data, rems=FakeRems(entitled=False)).tick(NOW)
    assert verdict(engine)[:2] == ("refused", "access_revoked")


@pytest.mark.parametrize("mode", ["request", "own"])
def test_a_request_with_no_token_is_token_invalid(engine, data, mode):  # noqa: F811
    deliver(engine, token=None)
    step = path(engine, data, mode=mode)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "token_invalid")
    assert step.client.asked == [] and step.started == []
    assert step.vault is None or step.vault.asked == step.vault.exchanged == []


@pytest.mark.parametrize("change", ["another digest", "another node", "not age"])
def test_a_sealed_token_that_is_not_the_one_signed_or_not_ours_is_token_invalid(  # noqa: F811
        engine, data, change):
    from node import keys
    if change == "another digest":
        deliver(engine, ciphertext=sealed(), token_digest=digest_of(sealed()))
    elif change == "another node":
        deliver(engine, ciphertext=sealed(recipient=age.recipient(keys.generate())))
    else:
        deliver(engine, ciphertext=b"at-SECRET")
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "token_invalid") and step.client.asked == []


def test_a_token_ls_login_refuses_is_token_invalid(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data)
    step.client.refused.add("at-SECRET")
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "token_invalid") and step.started == []


def test_someone_elses_token_is_token_invalid(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data, client=FakeLsLogin([VISAS.visa()], sub="bruno@example.org"))
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "token_invalid") and step.rems.asked == []


@pytest.mark.parametrize("accepted", [True, False], ids=["accepted", "refused"])
def test_the_sealed_token_is_cleared_once_the_request_is_checked(engine, data, accepted):  # noqa: F811
    deliver(engine)
    assert sealed_token_of(engine) is not None
    path(engine, data, rems=FakeRems(entitled=accepted)).tick(NOW)
    assert verdict(engine)[0] == ("accepted" if accepted else "refused")
    assert sealed_token_of(engine) is None


def test_an_outage_leaves_the_request_and_its_token_for_the_next_tick(engine, data):  # noqa: F811
    deliver(engine)

    class Down(FakeLsLogin):
        def member(self, token):
            raise request_path.lslogin.Unavailable("down")

    step = path(engine, data)
    step.client = Down([])
    step.tick(NOW)
    assert verdict(engine) == (None, None, None) and sealed_token_of(engine) is not None


def test_inputs_are_matched_by_the_input_nodes_name():
    two = {"nodes": [{"id": "reads", "type": "inputWorkflowNode"},
                     {"id": "ref", "type": "inputWorkflowNode"}],
           "edges": [{"source": "reads", "sourceHandle": "out", "target": "q"},
                     {"source": "ref", "sourceHandle": "out", "target": "q"}]}
    files = {"reads.fastq": "A", "ref.fa": "B", "notes.txt": "C"}
    assert match_inputs(two, files) == [("reads-out", "A"), ("ref-out", "B")]
    # Never guessed: one input over one file named otherwise is not a match.
    with pytest.raises(DataSourceError, match="'reads': 0 dataset files"):
        match_inputs(ONE_INPUT, {"anything.fq": "A"})
    with pytest.raises(DataSourceError, match="exactly one"):
        match_inputs(two, {"reads.fastq": "A", "reads.fq": "B", "ref.fa": "C"})


def test_fetched_ignores_what_the_payload_carries():
    class Check:
        def allow(self, tokens, ls_aai_id, values, now):
            return tokens == ["fetched"]

    assert Fetched(Check(), ["fetched"], True).allow(["carried"], "a", ["v"], NOW)
    assert not Fetched(Check(), ["fetched"], False).allow(["fetched"], "a", ["v"], NOW)
    # `none`: no visa check, REMS's entitlement is all of it.
    assert Fetched(None, [], True).allow(["carried"], "a", ["v"], NOW)
    assert not Fetched(None, ["fetched"], False).allow(["fetched"], "a", ["v"], NOW)


def _approve_one_input(engine):  # noqa: F811
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st", 1)
        row = repo.add_workflow_version(session, study_version_id=version.id,
                                        digest=workflow_digest(ONE_INPUT), raw=b"{}",
                                        steps=[], now=NOW)
        repo.approve_workflow_version(session, row.id, now=NOW)


class _Archive:
    def __init__(self):
        self.seen = []

    def fetch(self, ws, name, file, token):
        self.seen.append(token)
        ws.write_bytes(name, b"reads")


def test_the_token_is_asked_for_at_each_fetch_and_never_kept(tmp_path):
    from node.sda import SdaFile
    from workspace import Workspace

    handed = iter(["at-1-SECRET", "at-2-SECRET"])
    archive = _Archive()
    source = request_path.RequestInputs(archive, lambda: next(handed))
    assert archive.seen == [] and "SECRET" not in repr(vars(source))
    ws = Workspace(str(tmp_path))
    source.fetch(ws, "reads-out", ("sda", SdaFile("f1", "reads.fastq", 5, "x")))
    source.fetch(ws, "ref-out", ("sda", SdaFile("f2", "ref.fa", 5, "x")))
    assert archive.seen == ["at-1-SECRET", "at-2-SECRET"]
    assert "SECRET" not in repr(vars(source))
    assert all(b"SECRET" not in p.read_bytes() for p in tmp_path.iterdir())


@pytest.mark.parametrize("failure", [tokens.NoToken("revoked"),
                                     request_path.lslogin.Unavailable("down")])
def test_no_token_at_staging_fails_the_file_without_a_word_of_it(tmp_path, failure):
    from node.sda import SdaFile
    from workspace import Workspace

    def none():
        raise failure

    archive = _Archive()
    with pytest.raises(DataSourceError, match="no access token"):
        request_path.RequestInputs(archive, none).fetch(
            Workspace(str(tmp_path)), "reads-out", ("sda", SdaFile("f1", "r", 5, "x")))
    assert archive.seen == []


def test_in_own_the_run_asks_the_vault_with_the_staging_margin(engine, data):  # noqa: F811
    deliver(engine)
    vault = FakeVault(token="own-SECRET")
    step = path(engine, data, mode="own", vault=vault)
    step.tick(NOW)
    source = step.started[0][3]["request"]
    assert vault.asked == [("m-01", tokens.ACCESS_MARGIN)]     # the checks, at the tick
    assert source._token_for() == "own-SECRET"
    assert vault.asked[-1] == ("m-01", request_path.STAGING_MARGIN)
    assert "SECRET" not in repr(vars(source)) and vault.exchanged == []


def test_in_request_the_run_stages_with_the_requests_token(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    source = step.started[0][3]["request"]
    assert source._token_for() == "at-SECRET" and "SECRET" not in repr(vars(source))
    assert sealed_token_of(engine) is None      # held in memory for the run, nowhere else


def test_in_own_the_first_request_is_exchanged_and_the_next_uses_the_nodes_token(  # noqa: F811
        engine, data):
    deliver(engine)
    vault = FakeVault()
    step = path(engine, data, mode="own", vault=vault)
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")
    assert vault.exchanged == [("m-01", LS_AAI, "req_1", "at-SECRET")]
    assert step.client.asked == ["own-SECRET"]
    deliver(engine, token=b"at-2-SECRET", request_id="req_2")
    step.tick(NOW)
    assert verdict(engine, "req_2")[0] == "accepted" and len(vault.exchanged) == 1


def test_in_own_a_refused_exchange_is_token_invalid(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data, mode="own", vault=FakeVault(refuse=True))
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "token_invalid") and step.client.asked == []


def test_in_none_rems_alone_decides_and_no_token_is_asked_for(engine, data):  # noqa: F811
    deliver(engine, token=None)
    step = path(engine, data, mode="none")
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")
    assert step.rems.asked == [(LS_AAI, VALUE)]
    assert step.started[0][3]["request"]._token_for is None


def test_in_none_an_entitlement_revoked_in_rems_is_access_revoked(engine, data):  # noqa: F811
    deliver(engine, token=None)
    path(engine, data, mode="none", rems=FakeRems(entitled=False)).tick(NOW)
    assert verdict(engine)[:2] == ("refused", "access_revoked")


def test_in_none_an_sda_binding_cannot_be_read(engine, data):  # noqa: F811
    with db.writing(engine) as session:
        repo.dataset_binding(session, "EGAD1").type = "sda"
    deliver(engine, token=None)
    step = path(engine, data, mode="none")
    listed = []

    class Archive:
        def files(self, dataset_id, token):
            listed.append(token)
            return []

    step.sda = Archive()
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []
    assert listed == []


@pytest.mark.parametrize(("mode", "missing", "message"), [
    ("none", "rems", "BIOCHEF_REMS_URL"), ("request", "client", "LS Login"),
    ("request", "visa_check", "visa settings"), ("own", "vault", "vault"),
    ("always", None, "unknown")])
def test_a_request_path_without_what_its_mode_needs_is_refused(mode, missing, message):
    parts = {"rems": FakeRems(), "client": FakeLsLogin([]), "visa_check": REQUIRED,
             "vault": FakeVault()}
    if missing:
        parts[missing] = None
    with pytest.raises(ValueError, match=message):
        RequestPath(None, KEYS, node=NODE, mode=mode, start=None, **parts)


def test_an_archive_outage_while_staging_fails_the_run_with_its_reason(tmp_path):
    from node.sda import ArchiveUnavailable, SdaFile
    from workspace import Workspace

    class Down:
        def fetch(self, ws, name, file, token):
            raise ArchiveUnavailable("the archive could not be reached: OSError")

    source = request_path.RequestInputs(Down(), lambda: "at-SECRET")
    with pytest.raises(DataSourceError, match="staging 'reads-out': the archive could not") as raised:
        source.fetch(Workspace(str(tmp_path)), "reads-out", ("sda", SdaFile("f1", "r", 5, "x")))
    assert not isinstance(raised.value, ArchiveUnavailable)


def test_a_requests_run_carries_its_request_id_and_no_token(monkeypatch):
    import asyncio
    import os

    import main

    ran = {}

    async def execute(run_id, workflow, inputs, sources=None):
        ran["env"] = dict(os.environ)
        ran["run"] = main.RUNS.get(run_id)

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(main, "_execute", execute)
    monkeypatch.setattr(main, "API_LOOP", loop)
    source = request_path.RequestInputs(None, lambda: "at-SECRET")
    try:
        run_id = main.start_request_run("req_1", {"nodes": []}, [], {"request": source})
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()
    assert ran["run"].request_id == "req_1" and ran["run"].run_id == run_id
    assert not any("SECRET" in value for value in ran["env"].values())
    assert "SECRET" not in repr(vars(source))



def test_a_rems_refusal_leaves_the_request_for_the_next_tick(engine, data):  # noqa: F811
    deliver(engine)

    class Refusing(FakeRems):
        def entitled(self, sub, resid):
            raise request_path.rems_client.RemsError("REMS GET /entitlements: 401 []")

    path(engine, data, rems=Refusing()).tick(NOW)
    assert verdict(engine) == (None, None, None)


def test_requests_wait_unchecked_while_no_run_could_start(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data)
    step.can_start = lambda: False
    step.tick(NOW)
    assert verdict(engine) == (None, None, None) and step.client.asked == []


@pytest.mark.parametrize("name", ["demo-reads.fastq", "README"], ids=["other name", "other file"])
def test_a_workflow_whose_inputs_the_files_do_not_give_is_refused(engine, data, name):  # noqa: F811
    import os
    folder = os.path.join(data, "x")
    os.rename(os.path.join(folder, "reads.fastq"), os.path.join(folder, name))
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == ("refused", "dataset_not_bound", None)
    assert step.started == []


def test_a_binding_whose_folder_is_gone_is_refused(engine, data):  # noqa: F811
    import shutil
    shutil.rmtree(f"{data}/x")
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []


def test_an_archive_outage_leaves_the_request_for_the_next_tick(engine, data, monkeypatch):  # noqa: F811
    from node.sda import ArchiveUnavailable

    def down(self, bindings, token):
        raise ArchiveUnavailable("the archive could not be reached: OSError")

    monkeypatch.setattr(RequestPath, "_files", down)
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == (None, None, None) and step.started == []


def test_the_files_are_listed_only_for_an_entitled_member(engine, data, monkeypatch):  # noqa: F811
    listed = []
    real = RequestPath._files
    monkeypatch.setattr(RequestPath, "_files",
                        lambda self, b, t: listed.append(t) or real(self, b, t))
    deliver(engine)
    path(engine, data, rems=FakeRems(entitled=False)).tick(NOW)
    assert verdict(engine)[:2] == ("refused", "access_revoked") and listed == []


def test_a_link_in_a_bound_folder_cannot_lead_out_of_it(engine, data, tmp_path):  # noqa: F811
    outside = tmp_path / "outside.fastq"
    outside.write_text("@not\nTHE\n+\nDATA\n")
    reads = tmp_path / "root" / "x" / "reads.fastq"
    reads.unlink()
    reads.symlink_to(outside)
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []


def test_two_datasets_holding_a_file_of_the_same_name_are_refused(engine, data, tmp_path):  # noqa: F811
    from store.states import BindingSource
    other = tmp_path / "root" / "y"
    other.mkdir()
    (other / "reads.fastq").write_text("@r\nTTTT\n+\nIIII\n")
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD2", source=BindingSource.CONFIG,
                          type="localpath", location="y", visa_value=VALUE,
                          bound_by="config", now=NOW)
    deliver(engine, datasets=("EGAD1", "EGAD2"))
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []


def test_requests_are_held_unchecked_while_the_site_list_is_expired(engine, data):  # noqa: F811
    from datetime import timedelta
    with db.writing(engine) as session:
        repo.store_federation_list(session, version=1, raw=b"{}", signature="s", nodes=[],
                                   expires_at=NOW - timedelta(hours=1), now=NOW)
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == (None, None, None)
    assert step.client.asked == [] and step.started == []


def test_a_folder_the_node_cannot_read_is_refused(engine, data, monkeypatch):  # noqa: F811
    def unreadable(folder):
        raise PermissionError(13, "Permission denied", folder)

    monkeypatch.setattr(request_path.os, "listdir", unreadable)
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []


@pytest.mark.parametrize("state", [None, "application.state/submitted",
                                   "application.state/closed"],
                         ids=["not filed", "waiting for the dac", "closed"])
def test_an_entitlement_from_another_versions_application_does_not_count(engine, data, state):  # noqa: F811
    # REMS entitles per dataset: FakeRems says yes, as it would for an approved v0.
    rems_application(engine, state)
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing") and step.started == []
    assert step.rems.asked == []


def test_without_rems_no_application_is_needed(engine, data):  # noqa: F811
    rems_application(engine, None)
    deliver(engine)
    step = path(engine, data)
    step.rems = None
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")


def test_a_member_runs_on_their_own_application_not_the_proposers(engine, data):  # noqa: F811
    from node import requests
    from tests.fixtures.federation import Member
    second = Member()
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st", 1)
        version.members = [*version.members, {"member": "m-02"}]
        repo.add_member_key(session, study_version_id=version.id, member="m-02",
                            ls_aai_id=LS_AAI, signing_key=second.jwk(), result_key="age1",
                            binding_token="t")
        session.flush()
        repo.mark_identity_verified(session, version.id, "m-02", {"sub": LS_AAI})
        mine = repo.put_acceptance(session, study_version_id=version.id, member="m-02",
                                   at=NOW, raw=b"{}", now=NOW)
        mine.rems_state = "application.state/submitted"
    # The proposer's application (m-01) is approved; m-02's is not, yet.
    ciphertext = sealed()
    raw = signed_request(second, RECIPIENT, now=NOW, workflow=ONE_INPUT, member_id="m-02",
                         digest=workflow_digest(ONE_INPUT), token_digest=digest_of(ciphertext))
    with db.writing(engine) as session:
        requests.receive(session, raw, now=NOW, sealed_token=ciphertext)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing")
    assert step.client.asked == ["at-SECRET"]       # the token passed; the application did not


# Checks 1 to 9 come first, and nothing reaches out for a request they refuse


@pytest.mark.parametrize("mode", ["request", "own"])
@pytest.mark.parametrize(("fields", "code"), [
    ({"node": "node-b"}, "wrong_node"),
    ({"datasets": ("EGAD9",)}, "dataset_not_in_study"),
    ({"not_after": NOW}, "expired"),
])
def test_a_request_refused_at_checks_1_to_9_never_opens_its_token(  # noqa: F811
        engine, data, monkeypatch, mode, fields, code):
    opened = []
    monkeypatch.setattr(request_path, "open_request_token",
                        lambda keys, request: opened.append(request.request_id))
    deliver(engine, **fields)
    step = path(engine, data, mode=mode)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", code)
    assert opened == [] and step.client.asked == [] and step.started == []
    assert step.vault is None or step.vault.asked == step.vault.exchanged == []
    assert sealed_token_of(engine) is None


def ends(engine, at):  # noqa: F811
    with db.writing(engine) as session:
        repo.study_version_named(session, "st", 1).ends_at = at


@pytest.mark.parametrize("mode", ["request", "own"])
def test_a_request_under_an_ended_study_never_opens_its_token(  # noqa: F811
        engine, data, monkeypatch, mode):
    opened = []
    monkeypatch.setattr(request_path, "open_request_token",
                        lambda keys, request: opened.append(request.request_id))
    ends(engine, NOW)
    deliver(engine)
    step = path(engine, data, mode=mode)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "study_ended")
    assert opened == [] and step.client.asked == [] and step.started == []
    assert step.vault is None or step.vault.asked == step.vault.exchanged == []
    assert step.rems.asked == [] and step.rems.states_read == []
    assert sealed_token_of(engine) is None


def test_a_request_left_waiting_when_the_study_ends_is_refused(engine, data):  # noqa: F811
    ends(engine, NOW + timedelta(minutes=5))
    deliver(engine)

    class Down(FakeLsLogin):
        def member(self, token):
            raise request_path.lslogin.Unavailable("down")

    step = path(engine, data)
    up = step.client
    step.client = Down([])
    step.tick(NOW)
    assert verdict(engine) == (None, None, None)
    step.client = up
    step.tick(NOW + timedelta(minutes=10))
    assert verdict(engine)[:2] == ("refused", "study_ended")
    assert up.asked == [] and step.started == []


def test_a_request_that_passes_checks_1_to_9_on_the_second_pass_waits(  # noqa: F811
        engine, data, monkeypatch):
    from node.verify import Outcome, Result
    deliver(engine)
    monkeypatch.setattr(request_path.checks, "before_check_10",
                        lambda *args, **kwargs: (Result(Outcome.REFUSED), None))
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == (None, None, None)
    assert sealed_token_of(engine) is not None


def test_an_error_in_one_request_leaves_it_unchecked_and_the_others_go_on(  # noqa: F811
        engine, data, monkeypatch):
    deliver(engine)
    deliver(engine, request_id="req_2")
    step = path(engine, data)
    subject = step._subject

    def broken(request_id):
        if request_id == "req_1":
            raise TypeError("a row of the wrong shape")
        return subject(request_id)

    monkeypatch.setattr(step, "_subject", broken)
    step.tick(NOW)
    assert verdict(engine, "req_1") == (None, None, None)
    assert verdict(engine, "req_2")[0] == "accepted"


# LS Login refusing the node's own client (`own`)


def client_events(trail):
    import json
    return [json.loads(line)["event"] for line in trail.read_text().splitlines()
            if '"node.lslogin.client_' in line]


def client_refused(engine):  # noqa: F811
    with db.reading(engine) as session:
        status = repo.node_status(session)
        return None if status is None else status.lslogin_client_refused


def test_a_refused_node_client_holds_the_request_and_shows_until_it_is_taken(  # noqa: F811
        engine, data, tmp_path):
    deliver(engine)
    vault = FakeVault(refuse_client=True)
    step = path(engine, data, mode="own", vault=vault)
    step.tick(NOW)
    step.tick(NOW)
    assert verdict(engine) == (None, None, None) and sealed_token_of(engine) is not None
    assert client_refused(engine) == "invalid_client"
    assert client_events(tmp_path / "audit.jsonl") == ["node.lslogin.client_refused"]
    vault.refuse_client = False
    step.tick(NOW)
    assert verdict(engine)[0] == "accepted"
    assert client_refused(engine) is None
    assert client_events(tmp_path / "audit.jsonl") == ["node.lslogin.client_refused",
                                                       "node.lslogin.client_accepted"]


def test_nothing_is_shown_before_ls_login_answers_the_node_client(engine, data):  # noqa: F811
    path(engine, data, mode="own").tick(NOW)
    with db.reading(engine) as session:
        assert repo.node_status(session) is None


# An accepted request whose run did not start (#165)


def run_not_started_events(trail):
    import json
    return [json.loads(line) for line in trail.read_text().splitlines()
            if '"node.request.run_not_started"' in line]


def with_task(engine, request_id="req_1"):  # noqa: F811
    with db.writing(engine) as session:
        repo.put_task(session, task_id="task-1", attempt=1, lease_id="lease-1",
                      request_id=request_id, now=NOW)


def task_now(engine):  # noqa: F811
    with db.reading(engine) as session:
        task = repo.get_task(session, "task-1", 1)
        ends = [(row.task_id, state, reason)
                for row, state, reason in repo.task_ends_to_report(session)]
        return repo.task_state(session, task), ends


def runs_of(engine, request_id="req_1"):  # noqa: F811
    from sqlmodel import select
    from store.models import RunSummary
    with db.reading(engine) as session:
        return [(row.run_id, row.state, row.ended_at is not None) for row in session.exec(
            select(RunSummary).where(RunSummary.request_id == request_id))]


def left_accepted(engine, *, mirrored=None):  # noqa: F811
    """What a process that stopped between the verdict and link_run leaves: the
    request accepted with no run, its token cleared, its task held, and, when
    `mirrored` names a state, the run's row as the mirror last wrote it."""
    from store.states import Verdict
    deliver(engine)
    with_task(engine)
    with db.writing(engine) as session:
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED)
        repo.get_request(session, "req_1").sealed_token = None
        if mirrored is not None:
            # settle_lost_runs ends a run this process no longer holds at start.
            ended = NOW if mirrored == "SYSTEM_ERROR" else None
            repo.save_run(session, "run-old", state=mirrored, request_id="req_1",
                          started_at=NOW, ended_at=ended)


def counting(path_made):
    calls = []

    def start(*args, **task):
        calls.append(args)
        return "run-1"

    path_made.start = start
    return calls


def assert_settled(engine, trail, run_id=None):  # noqa: F811
    accepted, failed_check, linked = verdict(engine)
    assert (accepted, failed_check) == ("accepted", None) and linked is not None
    assert run_id is None or linked == run_id
    assert runs_of(engine) == [(linked, "SYSTEM_ERROR", True)]
    assert task_now(engine) == ("failed", [("task-1", "failed", "system_error")])
    assert [(event["request_id"], event["run_id"])
            for event in run_not_started_events(trail)] == [("req_1", linked)]


def test_an_accepted_request_whose_start_raises_ends_with_system_error(  # noqa: F811
        engine, data, tmp_path):
    deliver(engine)
    with_task(engine)
    step = path(engine, data)

    def start(*args, **task):
        raise RuntimeError("the API loop is gone")

    step.start = start
    step.tick(NOW)
    assert_settled(engine, tmp_path / "audit.jsonl")


def test_a_request_left_accepted_with_no_run_ends_with_system_error(  # noqa: F811
        engine, data, tmp_path):
    left_accepted(engine)
    assert task_now(engine) == ("queued", [])
    step = path(engine, data)
    calls = counting(step)
    step.tick(NOW)
    assert calls == []
    assert_settled(engine, tmp_path / "audit.jsonl")


@pytest.mark.parametrize("mirrored", ["SYSTEM_ERROR", "RUNNING"])
def test_a_run_an_earlier_process_mirrored_is_the_one_linked(  # noqa: F811
        engine, data, tmp_path, mirrored):
    left_accepted(engine, mirrored=mirrored)
    step = path(engine, data)
    calls = counting(step)
    step.tick(NOW)
    assert calls == []
    assert_settled(engine, tmp_path / "audit.jsonl", run_id="run-old")


def test_an_accepted_request_with_its_run_is_left_alone(engine, data, tmp_path):  # noqa: F811
    deliver(engine)
    with_task(engine)
    step = path(engine, data)

    def start(request_id, *args, **task):
        with db.writing(engine) as session:
            repo.save_run(session, "run-1", state="RUNNING", request_id=request_id,
                          started_at=NOW)
        return "run-1"

    step.start = start
    step.tick(NOW)
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")
    assert runs_of(engine) == [("run-1", "RUNNING", False)]
    assert task_now(engine) == ("running", [])
    assert run_not_started_events(tmp_path / "audit.jsonl") == []


@pytest.mark.parametrize("mirrored", [None, "RUNNING"])
def test_settling_a_request_twice_changes_nothing(engine, data, tmp_path, mirrored):  # noqa: F811
    left_accepted(engine, mirrored=mirrored)
    step = path(engine, data)
    counting(step)
    step.tick(NOW)
    first = verdict(engine)
    step.tick(NOW)
    assert verdict(engine) == first
    assert len(runs_of(engine)) == 1
    assert len(run_not_started_events(tmp_path / "audit.jsonl")) == 1


# The audit events of a request's run name the request and the task (#167)


def run_events(trail, run_id):
    import json
    return [event for event in map(json.loads, trail.read_text().splitlines())
            if event["event"] == "run.state" and event["run_id"] == run_id]


def started_for_real(engine, data, monkeypatch):  # noqa: F811
    """A request path whose start is main.start_request_run, with a run that moves
    to RUNNING and goes no further."""
    import asyncio

    import main
    from runs import RunState

    async def execute(run_id, workflow, inputs, sources=None):
        main.RUNS.advance(run_id, RunState.INITIALIZING)
        main.RUNS.advance(run_id, RunState.RUNNING)

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(main, "_execute", execute)
    monkeypatch.setattr(main, "API_LOOP", loop)
    step = path(engine, data)
    step.start = main.start_request_run
    return step, loop


def tick_and_run(step, loop):
    import asyncio
    try:
        step.tick(NOW)
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()


def test_a_run_a_task_brought_names_the_request_task_and_attempt(  # noqa: F811
        engine, data, monkeypatch, tmp_path):
    deliver(engine)
    with db.writing(engine) as session:
        repo.put_task(session, task_id="t-1", attempt=1, lease_id="l-1",
                      request_id="req_1", now=NOW)
    step, loop = started_for_real(engine, data, monkeypatch)
    tick_and_run(step, loop)
    accepted, _, run_id = verdict(engine)
    assert accepted == "accepted" and run_id is not None
    events = run_events(tmp_path / "audit.jsonl", run_id)
    assert [event["state"] for event in events] == ["QUEUED", "INITIALIZING", "RUNNING"]
    assert all((event["request_id"], event["task_id"], event["attempt"]) == ("req_1", "t-1", 1)
               for event in events)


def test_a_run_of_a_request_delivered_by_file_names_the_request_alone(  # noqa: F811
        engine, data, monkeypatch, tmp_path):
    deliver(engine)
    step, loop = started_for_real(engine, data, monkeypatch)
    tick_and_run(step, loop)
    run_id = verdict(engine)[2]
    events = run_events(tmp_path / "audit.jsonl", run_id)
    assert [event["state"] for event in events] == ["QUEUED", "INITIALIZING", "RUNNING"]
    assert all(event["request_id"] == "req_1" for event in events)
    assert not any("task_id" in event or "attempt" in event for event in events)


def test_the_stub_start_is_given_the_task_that_brought_the_request(engine, data):  # noqa: F811
    deliver(engine)
    with db.writing(engine) as session:
        repo.put_task(session, task_id="t-1", attempt=2, lease_id="l-1",
                      request_id="req_1", now=NOW)
    step = path(engine, data)
    step.tick(NOW)
    assert step.task_given == [{"task_id": "t-1", "attempt": 2}]


# Check 10 says why it refused


@pytest.mark.parametrize("mode", ["request", "none"])
def test_an_application_revoked_in_rems_is_access_revoked(engine, data, mode):  # noqa: F811
    rems_application(engine, "application.state/revoked")
    deliver(engine, token=None if mode == "none" else b"at-SECRET")
    step = path(engine, data, mode=mode)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "access_revoked") and step.started == []
    assert step.rems.asked == []


@pytest.mark.parametrize("state", ["application.state/draft", "application.state/rejected"])
def test_an_application_never_approved_is_visa_missing(engine, data, state):  # noqa: F811
    rems_application(engine, state)
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing") and step.started == []


@pytest.mark.parametrize("mode", ["request", "none"])
@pytest.mark.parametrize("state,code", [
    ("application.state/closed", "visa_missing"),
    ("application.state/revoked", "access_revoked"),
    ("application.state/approved", "access_revoked")])
def test_without_an_entitlement_the_application_is_read_again(  # noqa: F811
        engine, data, mode, state, code):
    # The intake last read it as approved, up to a minute ago.
    deliver(engine, token=None if mode == "none" else b"at-SECRET")
    step = path(engine, data, mode=mode, rems=FakeRems(entitled=False, state=state))
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", code) and step.started == []
    assert step.rems.states_read == [(LS_AAI, 7)]


def test_rems_down_when_the_application_is_read_again_leaves_the_request_waiting(  # noqa: F811
        engine, data):
    deliver(engine)
    step = path(engine, data, rems=FakeRems(entitled=False, state=None))
    step.tick(NOW)
    assert verdict(engine)[:2] == (None, None) and sealed_token_of(engine) is not None
    step.rems.state_now = "application.state/closed"
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing")


def test_the_application_of_an_entitled_member_is_not_read_again(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[0] == "accepted" and step.rems.states_read == []


def test_the_token_is_looked_at_before_rems(engine, data):  # noqa: F811
    rems_application(engine, "application.state/revoked")
    deliver(engine, token=None)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "token_invalid")
    assert step.rems.asked == []


def test_a_node_without_rems_never_says_access_revoked(engine, data):  # noqa: F811
    rems_application(engine, "application.state/revoked")
    deliver(engine)
    step = path(engine, data, visas=[])
    step.rems = None
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing")


def test_a_passport_without_a_visa_that_counts_is_visa_missing(engine, data):  # noqa: F811
    deliver(engine)
    step = path(engine, data, visas=[])
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing")
    assert step.rems.asked != []


def test_a_dataset_with_no_visa_value_is_visa_missing_without_asking_rems(  # noqa: F811
        engine, data):
    with db.writing(engine) as session:
        repo.dataset_binding(session, "EGAD1").visa_value = None
    deliver(engine)
    step = path(engine, data, rems=FakeRems(entitled=False))
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "visa_missing")
    assert step.rems.asked == []

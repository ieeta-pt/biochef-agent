"""What may leave a node: only what the workflow wires to an output block, judged
by the types its recipe declares (SPEC.md 6.5 and 8.3)."""

import json

import pytest

from node import runtime
from node.policy import LocalRules
from store import db, repo
from store.states import Verdict
from tests.store_support import NOW, RULES, add_version, fresh_database
from ui import views
from workspace import Workspace

VIEW, QUERY = "bcftools.view-1766432100000", "bcftools.query-1766432150000"
OUT_QUERY = f"output-{QUERY}-out"
OUT_VIEW = f"output-{VIEW}-out"


def _step(node_id, tool):
    return {"id": node_id, "type": "workflowNode",
            "data": {"repo": f"biochef-plugins-{tool}@sha256:ab", "paramValues": {}}}


def chain(view_also_leaves=False):
    """input → bcftools view → bcftools query → output, and maybe view → output too."""
    nodes = [{"id": "input-1766432000000", "type": "inputWorkflowNode"},
             _step(VIEW, "bcftools.view"), _step(QUERY, "bcftools.query"),
             {"id": OUT_QUERY, "type": "outputWorkflowNode"}]
    edges = [{"source": "input-1766432000000", "sourceHandle": "out", "target": VIEW,
              "targetHandle": "in"},
             {"source": VIEW, "sourceHandle": "out", "target": QUERY, "targetHandle": "in"},
             {"source": QUERY, "sourceHandle": "out", "target": OUT_QUERY}]
    if view_also_leaves:
        nodes.append({"id": OUT_VIEW, "type": "outputWorkflowNode"})
        edges.append({"source": VIEW, "sourceHandle": "out", "target": OUT_VIEW})
    return {"nodes": nodes, "edges": edges}


CATALOGUE = {VIEW: {"out": f"{VIEW}-out"}, QUERY: {"out": f"{QUERY}-out"}}
TYPES = {VIEW: {"out": ["VCF"]}, QUERY: {"out": ["TEXT"]}}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    return fresh_database(tmp_path)[1]


def approved(engine, workflow, digest="sha256:chain", asked=None):
    """A request's run under an approved version and an approved `workflow`.

    `asked` is the workflow the request names, when it is another one.
    """
    with db.writing(engine) as session:
        version = add_version(session)
        repo.approve_study_version(session, version.id, now=NOW)
        row = repo.add_workflow_version(session, study_version_id=version.id,
                                        digest=digest, raw=json.dumps(workflow).encode(),
                                        steps=[], now=NOW)
        repo.approve_workflow_version(session, row.id, now=NOW)
        repo.add_request(session, request_id="req_1", study_id=version.study_id,
                         study_version=1, study_digest=version.digest,
                         workflow_digest=asked or digest, member="m-01", node="node-a",
                         datasets=["EGAD1"], not_after=NOW, payload_digest="sha256:p",
                         raw=b"{}", now=NOW)
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED, run_id="run_1")
        repo.save_run(session, "run_1", state="COMPLETE", request_id="req_1")
        return row.id


def kept(engine, tmp_path, types=TYPES):
    (tmp_path / "ws").mkdir()
    ws = Workspace(str(tmp_path / "ws"))
    for handles in CATALOGUE.values():
        for name in handles.values():
            ws.write_bytes(name, b"12345")
    runtime.RunMirror(engine).workspace_kept("run_1", ws, {}, CATALOGUE, types)
    with db.reading(engine) as session:
        return repo.get_run(session, "run_1").egress_files


def test_only_what_is_wired_to_an_output_block_is_listed(engine, tmp_path):
    approved(engine, chain())
    assert [row["file"] for row in kept(engine, tmp_path)] == [f"{QUERY}-out"]


def test_an_output_wired_to_a_block_and_to_a_step_is_listed(engine, tmp_path):
    approved(engine, chain(view_also_leaves=True))
    assert [row["file"] for row in kept(engine, tmp_path)] == [f"{QUERY}-out", f"{VIEW}-out"]


def test_a_request_whose_workflow_is_not_stored_lists_nothing(engine, tmp_path):
    approved(engine, chain(), asked="sha256:another")
    assert kept(engine, tmp_path) == []


def test_each_listed_file_carries_the_types_its_recipe_declares(engine, tmp_path):
    approved(engine, chain(view_also_leaves=True))
    assert {row["file"]: row["types"] for row in kept(engine, tmp_path)} == {
        f"{QUERY}-out": ["TEXT"], f"{VIEW}-out": ["VCF"]}


class _Run:
    def __init__(self, *entries):
        self.egress_files = list(entries)


def _entry(name, types=None):
    entry = {"file": name, "size": 10, "sha256": "ab", "verdict": None, "reason": None}
    if types is not None:
        entry["types"] = types
    return entry


def judged(entry, allowed):
    return LocalRules().check(_Run(entry), {**RULES, "types": allowed})[0]


@pytest.mark.parametrize("allowed", [["TEXT"], ["text"]])
def test_a_text_output_passes_whatever_the_case(allowed):
    assert judged(_entry(f"{QUERY}-out", ["TEXT"]), allowed).verdict == "pass"


def test_a_text_output_is_held_where_the_study_allows_only_vcf():
    verdict = judged(_entry(f"{QUERY}-out", ["TEXT"]), ["VCF"])
    assert verdict.verdict == "held_back"
    assert verdict.reason == "it can be TEXT, which the study does not allow"


def test_an_output_that_can_be_sam_needs_both_types():
    entry = _entry("minimap2.align-1766432100000-out", ["SAM", "TEXT"])
    held = judged(entry, ["TEXT"])
    assert held.verdict == "held_back"
    assert held.reason == "it can be SAM, which the study does not allow"
    assert judged(entry, ["TEXT", "SAM"]).verdict == "pass"


@pytest.mark.parametrize(("name", "allowed"), [("tabela.tsv", ["tsv"]),
                                               ("count-out", ["count-out"])])
def test_the_suffix_of_the_name_still_counts(name, allowed):
    assert judged(_entry(name, ["TEXT"]), allowed).verdict == "pass"
    assert judged(_entry(name), allowed).verdict == "pass"


def test_an_output_whose_recipe_declares_no_type_is_judged_by_its_name_alone():
    assert judged(_entry(f"{QUERY}-out", []), ["TEXT"]).verdict == "held_back"


def page(engine, workflow_id):
    with db.reading(engine) as session:
        return views.workflow_page(session, repo.get_workflow_version(session, workflow_id))


def test_the_approval_page_says_what_leaves(engine):
    one = page(engine, approved(engine, chain()))
    assert one["leaves"] == [{"step": QUERY, "output": "out", "also_read_by": []}]


def test_the_approval_page_says_when_an_output_also_goes_to_a_step(engine):
    two = page(engine, approved(engine, chain(view_also_leaves=True)))
    assert two["leaves"] == [{"step": QUERY, "output": "out", "also_read_by": []},
                             {"step": VIEW, "output": "out", "also_read_by": [QUERY]}]


def web(engine):  # noqa: F811
    from tests.ui_support import client_for, dev_settings
    return client_for(dev_settings(), bind=engine)


def test_an_output_name_with_html_is_shown_as_text(engine):
    hostile = '<img src=x onerror="alert(1)">'
    workflow = {"nodes": [_step(QUERY, "bcftools.query"),
                          {"id": OUT_QUERY, "type": "outputWorkflowNode"}],
                "edges": [{"source": QUERY, "sourceHandle": hostile, "target": OUT_QUERY}]}
    text = web(engine).get(f"/ui/workflows/{approved(engine, workflow)}").text
    assert hostile not in text and "&lt;img src=x" in text


def test_a_workflow_with_no_output_block_says_nothing_leaves(engine):
    workflow = {"nodes": [_step(QUERY, "bcftools.query")], "edges": []}
    text = web(engine).get(f"/ui/workflows/{approved(engine, workflow)}").text
    assert "Leaves this node" in text and "Nothing leaves this node" in text


def test_a_named_version_that_only_lets_more_leave_says_so(engine):
    first = approved(engine, chain())
    with db.writing(engine) as session:
        base = repo.get_workflow_version(session, first)
        base.name, base.version = "allele-frequency", "1.0.0"
        row = repo.add_workflow_version(
            session, study_version_id=base.study_version_id, digest="sha256:more",
            raw=json.dumps(chain(view_also_leaves=True)).encode(), steps=[],
            name="allele-frequency", version="1.1.0", now=NOW)
        second = row.id
    assert ("added", f"leaves this node: {VIEW}  out") in page(engine, second)["changes"]
    text = web(engine).get(f"/ui/workflows/{second}").text
    assert f"leaves this node: {VIEW}  out" in text


def test_a_run_listed_before_types_existed_still_shows(engine):
    approved(engine, chain())
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=[
            {"file": "old.tsv", "size": 3, "sha256": "ab", "verdict": "pass",
             "reason": "allowed type"}])
    response = web(engine).get("/ui/runs/run_1")
    assert response.status_code == 200 and "old.tsv" in response.text


def test_the_run_page_shows_the_types_of_each_file(engine):
    approved(engine, chain())
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=[
            {"file": f"{QUERY}-out", "size": 3, "sha256": "ab", "verdict": None,
             "reason": None, "types": ["TEXT", "SAM"]}])
    assert "TEXT, SAM" in web(engine).get("/ui/runs/run_1").text


def test_with_no_passing_file_the_page_offers_no_release(engine):
    from store.states import EgressState
    from tests.ui_support import client_for, dev_settings
    approved(engine, chain())
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=[
            {"file": f"{QUERY}-out", "size": 3, "sha256": "ab", "verdict": "held_back",
             "reason": "it can be TEXT, which the study does not allow", "types": ["TEXT"]}])
        for state in (EgressState.RULES_PENDING, EgressState.AWAITING_REVIEW):
            repo.set_egress_state(session, "run_1", state, NOW)
    text = client_for(dev_settings(egress_mode="manual"), bind=engine).get(
        "/ui/runs/run_1").text
    assert "Withhold and sign" in text and "Release 0 files" not in text


@pytest.mark.parametrize("mode", ["manual", "airlock"])
@pytest.mark.parametrize("files", [[], [
    {"file": f"{QUERY}-out", "size": 3, "sha256": "ab", "verdict": "held_back",
     "reason": "it can be TEXT, which the study does not allow", "types": ["TEXT"]}]],
    ids=["no output block", "nothing passes"])
def test_a_result_withheld_when_judged_says_nobody_was_asked(engine, mode, files):
    from store.states import EgressState
    from tests.ui_support import client_for, dev_settings
    approved(engine, chain())
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=files)
        for state in (EgressState.RULES_PENDING, EgressState.WITHHELD):
            repo.set_egress_state(session, "run_1", state, NOW, retain_seconds=60)
    text = client_for(dev_settings(egress_mode=mode), bind=engine).get("/ui/runs/run_1").text
    assert "Not asked: no file passed the output rules" in text
    assert "Withheld by the airlock" not in text and "Not reached yet" not in text
    assert "Not judged yet" not in text
    assert ("sends no file out of this node" in text) == (not files)

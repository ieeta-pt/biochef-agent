"""Workflows as the editor makes them, run on a node: what is listed, and what the study's
output rules let through (SPEC.md 6.5)."""

import asyncio
import json
import os

import pytest

import convert
import main
from node import request_path, runtime
from node.policy import LocalRules
from node.runtime import RunMirror
from runs import RunState, RunStore
from store import db, migrate, repo
from store.states import MessageKind, Verdict
from tests.store_support import NOW, add_version
from tests.test_async_runs import _Registry
from tests.test_node_runtime import worker

TYPES = ["TEXT", "NUM", "LIST", "JSON"]
"""The types the study allows out."""

FASTQ_INFO = {
    "nodes": [{"id": "fastq.info-1766432100000", "type": "workflowNode",
               "data": {"repo": "biochef-plugins-gto.fastq.info@sha256:" + "a" * 64,
                        "paramValues": {}}},
              {"id": "input-1766432000000", "type": "inputWorkflowNode"},
              {"id": "output-fastq.info-1766432100000-out", "type": "outputWorkflowNode"}],
    "edges": [{"source": "fastq.info-1766432100000", "sourceHandle": "out",
               "target": "output-fastq.info-1766432100000-out"},
              {"source": "input-1766432000000", "sourceHandle": "out",
               "target": "fastq.info-1766432100000", "targetHandle": "in"}]}
"""One step, its input and its output block."""

VIEW, QUERY = "bcftools.view-1766432100000", "bcftools.query-1766432150000"
CANVAS = {
    "nodes": [{"id": QUERY, "type": "workflowNode",
               "data": {"repo": "biochef-plugins-bcftools.query@sha256:" + "d" * 64,
                        "paramValues": {}}},
              {"id": VIEW, "type": "workflowNode",
               "data": {"repo": "biochef-plugins-bcftools.view@sha256:" + "b" * 64,
                        "paramValues": {}}},
              {"id": "input-1766432000000", "type": "inputWorkflowNode"},
              {"id": f"output-{QUERY}-out", "type": "outputWorkflowNode"}],
    "edges": [{"source": "input-1766432000000", "sourceHandle": "out", "target": VIEW,
               "targetHandle": "in"},
              {"source": VIEW, "sourceHandle": "out", "target": QUERY, "targetHandle": "in"},
              {"source": QUERY, "sourceHandle": "out", "target": f"output-{QUERY}-out"}]}
"""Two steps in a chain, and only the last wired to an output block."""

WRITTEN = {f"{VIEW}-out": b"##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"
                          b"\tS1\n1\t100\t.\tA\tG\t50\tPASS\tAF=0.5\t0/1\n",
           f"{QUERY}-out": b"1\t100\t0.5\n"}
"""What the two steps of CANVAS write."""

BUNDLES = {
    "fastq.info": {"io": {"inputs": [{"name": "in", "types": ["FASTQ"], "mode": "file"}],
                          "outputs": [{"name": "out", "types": ["TEXT"], "mode": "stdout"}]}},
    "bcftools.view": {"io": {"inputs": [{"name": "in", "types": ["VCF"], "mode": "file"}],
                             "outputs": [{"name": "out", "types": ["VCF"], "mode": "stdout"}]}},
    "bcftools.query": {"io": {"inputs": [{"name": "in", "types": ["VCF"], "mode": "file"}],
                              "outputs": [{"name": "out", "types": ["TEXT"],
                                           "mode": "stdout"}]}},
}


class _Tools(_Registry):
    """A registry that serves each test tool's bundle under its own name."""

    def __init__(self, name):
        super().__init__()
        self.bundle_bytes = json.dumps({"id": name, "name": name, "bin": "tool",
                                        "parameters": [], **BUNDLES[name]}).encode()


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setattr(convert, "TOOL_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(main, "RUN_ROOT", str(tmp_path / "runs"))
    monkeypatch.setattr(main, "RUNS", RunStore())
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    convert.tools.clear()
    real_fetch = convert.fetch_tool

    def fetch(tool_id, repo):
        convert.client = _Tools(tool_id.split("-")[0])
        return real_fetch(tool_id, repo)

    monkeypatch.setattr(convert, "fetch_tool", fetch)
    url = f"sqlite:///{tmp_path}/agent.db"
    migrate.upgrade(url)
    bind = db.make_engine(url)
    mirror = RunMirror(bind)
    monkeypatch.setattr(main, "MIRROR", mirror)
    main.RUNS.observer = mirror
    yield bind
    convert.tools.clear()


def run_on_the_node(bind, tmp_path, monkeypatch, workflow, written):
    """The request's run of `workflow`, approved under a study allowing TYPES, with
    each step writing `written[step]`. Returns its row once it is listed."""
    with db.writing(bind) as session:
        version = add_version(session)
        version.output_rules = {**version.output_rules, "types": TYPES}
        repo.approve_study_version(session, version.id, now=NOW)
        row = repo.add_workflow_version(session, study_version_id=version.id,
                                        digest="sha256:editor",
                                        raw=json.dumps(workflow).encode(), steps=[], now=NOW)
        repo.approve_workflow_version(session, row.id, now=NOW)
        repo.add_request(session, request_id="req_1", study_id=version.study_id,
                         study_version=1, study_digest=version.digest,
                         workflow_digest="sha256:editor", member="m-01", node="node-a",
                         datasets=["EGAD1"], not_after=NOW, payload_digest="sha256:p",
                         raw=b"{}", now=NOW)

    def fake_run(ws, timeout_s=None, **kwargs):
        for name, data in written.items():
            with open(os.path.join(ws.path, name), "wb") as handle:
                handle.write(data)
        return 0, "", ""

    monkeypatch.setattr(main, "run_snakemake", fake_run)
    data = tmp_path / "reads.fastq"
    data.write_bytes(b"@r\nACGT\n+\nIIII\n")
    run = main.RUNS.create(caller=None, authenticated_by="node", request_id="req_1")
    with db.writing(bind) as session:
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED, run_id=run.run_id)
    source = request_path.RequestInputs(None, None)
    inputs = [(source.name, "input-1766432000000-out", ("localpath", str(data)))]
    asyncio.run(main._execute(run.run_id, json.dumps(workflow), inputs,
                              sources={source.name: source}))
    assert main.RUNS.get(run.run_id).state is RunState.COMPLETE
    with db.reading(bind) as session:
        return repo.get_run(session, run.run_id)


def test_the_one_file_of_a_single_step_passes_as_text(node, tmp_path, monkeypatch):
    row = run_on_the_node(node, tmp_path, monkeypatch, FASTQ_INFO,
                          {"fastq.info-1766432100000-out": b"reads 1\n"})
    assert [(entry["file"], entry["types"]) for entry in row.egress_files] == [
        ("fastq.info-1766432100000-out", ["TEXT"])]
    with db.reading(node) as session:
        request = repo.get_request(session, "req_1")
        rules = repo.study_version_named(session, request.study_id, 1).output_rules
    [verdict] = LocalRules().check(row, rules)
    assert verdict.verdict == "pass"


def test_the_canvas_workflow_lists_only_what_bcftools_query_gives(node, tmp_path,
                                                                   monkeypatch):
    row = run_on_the_node(node, tmp_path, monkeypatch, CANVAS, WRITTEN)
    assert [entry["file"] for entry in row.egress_files] == [f"{QUERY}-out"]
    assert os.path.exists(os.path.join(row.workspace_path, f"{VIEW}-out"))


def withdraw_the_workflow(session, version):
    [row] = repo.workflow_versions(session, version.id)
    repo.withdraw_workflow_version(session, row.id, now=NOW)


def approve_a_newer_version(session, version):
    newer = add_version(session, version=2)
    repo.approve_study_version(session, newer.id, now=NOW)


@pytest.mark.parametrize("change", [withdraw_the_workflow, approve_a_newer_version])
def test_what_changes_while_it_runs_puts_nothing_more_on_the_list(node, tmp_path, monkeypatch,
                                                                  change):
    kept = RunMirror.workspace_kept

    def changed_first(self, *args, **kwargs):
        with db.writing(node) as session:
            change(session, repo.study_version_named(session, "st-01", 1))
        return kept(self, *args, **kwargs)

    monkeypatch.setattr(RunMirror, "workspace_kept", changed_first)
    row = run_on_the_node(node, tmp_path, monkeypatch, CANVAS, WRITTEN)
    assert [(entry["file"], entry["types"]) for entry in row.egress_files] == [
        (f"{QUERY}-out", ["TEXT"])]


def test_the_files_are_read_with_no_write_open(node, tmp_path, monkeypatch):
    """A large one takes long, and every other write waits five seconds at most."""
    listed, writing = runtime._listed, []

    def listing(ws, name):
        writing.append(db.open_write(node) is not None)
        return listed(ws, name)

    monkeypatch.setattr(runtime, "_listed", listing)
    run_on_the_node(node, tmp_path, monkeypatch, CANVAS, WRITTEN)
    assert writing == [False]


def test_a_workflow_with_no_output_block_is_withheld_on_the_next_tick(node, tmp_path, monkeypatch):
    nothing_out = {"nodes": [entry for entry in CANVAS["nodes"]
                             if entry["type"] != "outputWorkflowNode"],
                   "edges": CANVAS["edges"][:2]}
    row = run_on_the_node(node, tmp_path, monkeypatch, nothing_out, WRITTEN)
    assert row.egress_files == []
    worker(node).tick(now=NOW)
    with db.reading(node) as session:
        assert repo.get_run(session, row.run_id).egress_state == "withheld"
        assert repo.last_message_of(session, row.run_id, MessageKind.WITHHELD_RESULT)

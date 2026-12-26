"""Check 11 with the payload's `inputs`: which dataset each input node reads (SPEC.md 6.3)."""

import base64
import hashlib
import json
from pathlib import Path

import pyrage
import pytest

from node import request_path
from node.request_path import Inputs
from store import db, repo
from store.states import BindingSource
from tests.fixtures.federation import signed_request, workflow_digest
from tests.store_support import NOW
from tests.test_node_request_path import (ONE_INPUT, FakeRems, data, deliver, path,  # noqa: F401
                                          verdict)
from tests.test_node_verify import MEMBER, RECIPIENT, engine  # noqa: F401

TWO_INPUTS = {"nodes": [{"id": "input-1", "type": "inputWorkflowNode"},
                        {"id": "input-2", "type": "inputWorkflowNode"},
                        {"id": "qc", "type": "workflowNode",
                         "data": {"repo": "biochef/x@sha256:ab", "paramValues": {}}}],
              "edges": [{"source": "input-1", "sourceHandle": "out", "target": "qc",
                         "targetHandle": "a"},
                        {"source": "input-2", "sourceHandle": "out", "target": "qc",
                         "targetHandle": "b"}]}


def plain(workflow=ONE_INPUT, **payload):
    return json.dumps({"visas": [], "workflow": workflow, **payload}).encode()


def with_inputs(engine, inputs, **fields):  # noqa: F811
    deliver(engine, plaintext=plain(**({} if inputs is ... else {"inputs": inputs})), **fields)


def folder(data, name, *files):  # noqa: F811
    where = Path(data) / name
    where.mkdir(exist_ok=True)
    for file in files:
        (where / file).write_text("x")
    return where


def bound(engine, dataset, location, kind="localpath"):  # noqa: F811
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id=dataset, source=BindingSource.CONFIG,
                          type=kind, location=location,
                          visa_value=f"https://dac.test/datasets/{dataset}",
                          bound_by="config", now=NOW)


def two_inputs(engine, inputs, datasets=("EGAD1", "EGAD2")):  # noqa: F811
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st", 1)
        row = repo.add_workflow_version(session, study_version_id=version.id,
                                        digest=workflow_digest(TWO_INPUTS), raw=b"{}",
                                        steps=[], now=NOW)
        repo.approve_workflow_version(session, row.id, now=NOW)
    raw = signed_request(MEMBER, RECIPIENT, now=NOW, workflow=TWO_INPUTS,
                         digest=workflow_digest(TWO_INPUTS), datasets=datasets,
                         plaintext=plain(TWO_INPUTS, inputs=inputs))
    from node import requests
    with db.writing(engine) as session:
        requests.receive(session, raw, now=NOW)


def staged(step):
    return {slot: Path(spec[1]).name for _, slot, spec in step.started[0][2]}


@pytest.mark.parametrize("name", ["SRR000001_1.fq.gz", "patients.fastq"])
def test_inputs_give_the_input_its_datasets_one_file_whatever_its_name(engine, data, name):  # noqa: F811
    (Path(data) / "x" / "reads.fastq").unlink()
    folder(data, "x", name)
    with_inputs(engine, {"reads": {"dataset": "EGAD1"}})
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")
    assert staged(step) == {"reads-out": name}


@pytest.mark.parametrize("inputs", [
    {"reads": {"dataset": "EGAD2"}},                       # a dataset the request does not name
    {"other": {"dataset": "EGAD1"}},                       # the block is missing
    {"reads": {"dataset": "EGAD1"}, "more": {"dataset": "EGAD1"}},   # a block too many
    {"reads": {"dataset": "EGAD1", "file": "a.fq"}},       # an unknown field
    {"reads": "EGAD1"},
    None, [], "EGAD1",                                     # not an object
], ids=["not named", "missing", "extra", "unknown field", "entry not object",
        "null", "list", "string"])
def test_inputs_that_do_not_give_one_file_refuse_the_request(engine, data, inputs):  # noqa: F811
    (Path(data) / "x" / "reads.fastq").unlink()
    folder(data, "x", "a.fq")
    with_inputs(engine, inputs)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []


def test_a_dataset_of_several_files_gives_the_one_named_after_the_block(engine, data):  # noqa: F811
    folder(data, "x", "notes.txt")
    with_inputs(engine, {"reads": {"dataset": "EGAD1"}})
    step = path(engine, data)
    step.tick(NOW)
    assert staged(step) == {"reads-out": "reads.fastq"}


def test_several_files_and_none_named_after_the_block_refuse(engine, data):  # noqa: F811
    (Path(data) / "x" / "reads.fastq").unlink()
    folder(data, "x", "a.fq", "b.fq")
    with_inputs(engine, {"reads": {"dataset": "EGAD1"}})
    path(engine, data).tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound")


def test_a_hidden_file_does_not_count(engine, data):  # noqa: F811
    (Path(data) / "x" / "reads.fastq").unlink()
    folder(data, "x", "a.fq", ".DS_Store")
    with_inputs(engine, {"reads": {"dataset": "EGAD1"}})
    step = path(engine, data)
    step.tick(NOW)
    assert staged(step) == {"reads-out": "a.fq"}


def test_without_inputs_a_hidden_file_is_not_listed_either(engine, data):  # noqa: F811
    folder(data, "x", ".reads.fastq.swp", ".DS_Store")
    with_inputs(engine, ...)
    step = path(engine, data)
    step.tick(NOW)
    assert staged(step) == {"reads-out": "reads.fastq"}


@pytest.mark.parametrize("inputs", [..., {}], ids=["absent", "empty"])
def test_a_request_without_inputs_runs_as_before(engine, data, inputs):  # noqa: F811
    with_inputs(engine, inputs)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine) == ("accepted", None, "run-1")
    assert staged(step) == {"reads-out": "reads.fastq"}


def test_the_same_dataset_can_feed_two_blocks(engine, data):  # noqa: F811
    folder(data, "y", "cohort.vcf")
    bound(engine, "EGAD2", "y")
    two_inputs(engine, {"input-1": {"dataset": "EGAD2"}, "input-2": {"dataset": "EGAD2"}},
               datasets=("EGAD2",))
    step = path(engine, data, mode="none")
    step.tick(NOW)
    assert verdict(engine)[:2] == ("accepted", None)
    assert staged(step) == {"input-1-out": "cohort.vcf", "input-2-out": "cohort.vcf"}


def test_two_datasets_may_hold_files_of_the_same_name_with_inputs(engine, data):  # noqa: F811
    folder(data, "y", "reads.fastq")
    bound(engine, "EGAD2", "y")
    two_inputs(engine, {"input-1": {"dataset": "EGAD1"}, "input-2": {"dataset": "EGAD2"}})
    step = path(engine, data, mode="none")
    step.tick(NOW)
    assert verdict(engine)[:2] == ("accepted", None)
    found = {slot: spec[1] for _, slot, spec in step.started[0][2]}
    assert found["input-1-out"].endswith("/x/reads.fastq")
    assert found["input-2-out"].endswith("/y/reads.fastq")


def test_without_inputs_two_datasets_with_the_same_file_name_still_refuse():
    inputs = Inputs({"EGAD1": {"reads.fastq": "A"}, "EGAD2": {"reads.fastq": "B"}})
    for payload in ({"workflow": ONE_INPUT}, {"workflow": ONE_INPUT, "inputs": {}}):
        assert not inputs.match(payload)
        assert "two datasets hold a file named 'reads.fastq'" in inputs.problem


def test_a_dataset_no_input_uses_is_no_reason_to_refuse():
    inputs = Inputs({"EGAD1": {"a.fq": "A"}, "EGAD2": {"b.fq": "B"}})
    assert inputs.match({"workflow": ONE_INPUT, "inputs": {"reads": {"dataset": "EGAD1"}}})
    assert inputs.matched == [("request", "reads-out", "A")]


def test_an_archive_dataset_of_one_file_gives_it(engine, data):  # noqa: F811
    from node.sda import SdaFile
    with db.writing(engine) as session:
        repo.dataset_binding(session, "EGAD1").type = "sda"
    with_inputs(engine, {"reads": {"dataset": "EGAD1"}})
    step = path(engine, data)

    class Archive:
        def files(self, location, token):
            return [SdaFile("f1", "urn-neuro-0001.bam", 5, "x")]

    step.sda = Archive()
    step.tick(NOW)
    assert verdict(engine)[:2] == ("accepted", None)
    ((_, slot, (kind, item)),) = step.started[0][2]
    assert (slot, kind, item.name) == ("reads-out", "sda", "urn-neuro-0001.bam")


# The editor's request in editor_v1/vectores: synthetic keys, made and checked with the
# hub's code. It opens with the node's key there, and its inputs choose the file.
VECTOR = json.loads((Path(__file__).parent / "fixtures" / "editor_request.json").read_text())


def test_the_editors_request_opens_and_its_inputs_choose_the_file():
    identity = pyrage.x25519.Identity.from_str(VECTOR["node_encryption_identity"])
    ciphertext = base64.b64decode(VECTOR["task"]["payload"]["ciphertext"])
    opened = pyrage.decrypt(ciphertext, [identity])
    job = VECTOR["task"]["job_request"]
    assert "sha256:" + hashlib.sha256(opened).hexdigest() == job["payload_digest"]
    payload = json.loads(opened)
    (dataset,) = job["datasets"]
    inputs = Inputs({dataset: {"HG00096.chrom20.fastq.gz": "the file"}})
    assert inputs.match(payload), inputs.problem
    assert inputs.matched == [(request_path.RequestInputs.name, "input-1766432000000-out",
                               "the file")]


@pytest.mark.parametrize("inputs", [None, [], ""], ids=["null", "list", "string"])
def test_inputs_that_are_not_an_object_refuse_even_where_names_would_match(  # noqa: F811
        engine, data, inputs):
    with_inputs(engine, inputs)
    step = path(engine, data)
    step.tick(NOW)
    assert verdict(engine)[:2] == ("refused", "dataset_not_bound") and step.started == []

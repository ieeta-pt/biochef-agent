"""What a node says in public about a dataset, and the type its files look like."""

import gzip
import hashlib
import json
import logging

import jsonschema
import pytest

from node import datasets
from node import keys as node_keys
from store import migrate
from tests.ui_support import client_for, dev_settings
from tests.test_ui_datasets import engine, root  # noqa: F401  (fixtures)
from ui import app as ui_app

READ = "@read{n}\nACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGT\n+\n" + "I" * 52 + "\n"
FASTQ = "".join(READ.format(n=n) for n in range(8))
FASTA = ">chr1\nACGTACGTACGTACGTACGTACGTACGT\nACGTACGTACGT\n"
SECRET_LINE = "ACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGTACGT"

DESCRIBED = """
EGAD1:
  type: localpath
  location: reads
  title: Cardiology cohort
  data_type: FASTQ
  references: [GRCh38]
  use_conditions:
    - {label: Health or medical research, code: DUO:0000006}
    - {label: Not for profit}
  size: {unit: people, from: 100, to: 1000}
EGAD2:
  type: localpath
  location: reads
  title: Without a type
EGAD3:
  type: sda
  location: EGAD00001000003
"""

# A dataset of the site list, as the hub's `sitelist check` takes it
# (hub/sitelist/sitelist.py in ieeta-pt/biochef-hub).
SITE_LIST_DATASET = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "title"],
    "properties": {
        "id": {"type": "string", "pattern": r"^[A-Za-z0-9._:-]{1,128}\Z"},
        "title": {"type": "string", "minLength": 1, "maxLength": 200},
        "description": {"type": "string", "minLength": 1, "maxLength": 2000},
        "data_type": {"type": "string", "maxLength": 64},
        "references": {"type": "array", "maxItems": 8,
                       "items": {"type": "string", "minLength": 1, "maxLength": 64}},
        "use_conditions": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["label"],
            "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 300},
                           "code": {"type": "string", "minLength": 1, "maxLength": 64}}}},
        "size": {"type": "object", "additionalProperties": False,
                 "required": ["unit", "from", "to"],
                 "properties": {"unit": {"enum": ["people", "samples", "records", "files"]},
                                "from": {"type": "integer", "minimum": 0},
                                "to": {"type": "integer", "minimum": 10}}},
    },
}


@pytest.fixture
def node(tmp_path, monkeypatch):
    keys = tmp_path / "keys"
    node_keys.init(keys)
    node_keys.make_certificate(keys)
    (tmp_path / "data" / "reads").mkdir(parents=True)
    (tmp_path / "data" / "reads" / "a.fastq").write_text(FASTQ)
    (tmp_path / "data" / "reads" / "b.fastq").write_text(FASTQ)
    (tmp_path / "datasets.yaml").write_text(DESCRIBED)
    for name, value in {
            "BIOCHEF_NODE_NAME": "silo-a", "BIOCHEF_MEMBER_TOKEN": "request",
            "BIOCHEF_NODE_SIGNING_KEY": keys / node_keys.SIGNING_FILE,
            "BIOCHEF_NODE_ENCRYPTION_KEY": keys / node_keys.ENCRYPTION_FILE,
            "BIOCHEF_COORDINATOR_CLIENT_CERT": keys / node_keys.CERTIFICATE_FILE,
            "BIOCHEF_LOCAL_ROOT": tmp_path / "data",
            "BIOCHEF_DATASET_BINDINGS_FILE": tmp_path / "datasets.yaml"}.items():
        monkeypatch.setenv(name, str(value))
    return tmp_path


def _bindings(node, text):
    (node / "datasets.yaml").write_text(text)


# The export


def test_the_four_fields_are_exported_as_the_site_list_takes_them(node, capsys):
    assert node_keys.main(["export"]) == 0
    said = capsys.readouterr()
    exported = json.loads(said.out)["datasets"]
    assert exported[0] == {
        "id": "EGAD1", "title": "Cardiology cohort", "data_type": "FASTQ",
        "references": ["GRCh38"],
        "use_conditions": [{"label": "Health or medical research", "code": "DUO:0000006"},
                           {"label": "Not for profit"}],
        "size": {"unit": "people", "from": 100, "to": 1000}}
    for dataset in exported:
        jsonschema.validate(dataset, SITE_LIST_DATASET)


def test_a_dataset_without_a_type_is_exported_with_a_warning(node, capsys):
    assert node_keys.main(["export"]) == 0
    said = capsys.readouterr()
    assert {"id": "EGAD2", "title": "Without a type"} in json.loads(said.out)["datasets"]
    assert "EGAD2 has no data_type" in said.err and "EGAD1 has no data_type" not in said.err


BAD = [
    ("data_type: [FASTQ]", "data_type"),
    ("data_type: ''", "data_type"),
    ("data_type: " + "X" * 65, "data_type"),
    ("references: GRCh38", "references"),
    ("references: [" + ", ".join(["r"] * 9) + "]", "references"),
    ("references: ['" + "r" * 65 + "']", "reference"),
    ("use_conditions: [{code: DUO:0000006}]", "use condition"),
    ("use_conditions: [{label: x, url: y}]", "use condition"),
    ("use_conditions: [{label: '" + "l" * 301 + "'}]", "use condition label"),
    ("use_conditions: [{label: x, code: '" + "c" * 65 + "'}]", "use condition code"),
    ("size: {unit: people, from: 120, to: 1000}", "size"),
    ("size: {unit: people, from: 100, to: 1500}", "size"),
    ("size: {unit: people, from: 0, to: 1}", "size"),
    ("size: {unit: people, from: 1000, to: 100}", "size"),
    ("size: {unit: people, from: 100, to: 1000.0}", "size"),
    ("size: {unit: people, from: false, to: 10}", "size"),
    ("size: {unit: patients, from: 100, to: 1000}", "size unit"),
    ("size: {unit: people, from: 100}", "size"),
]


@pytest.mark.parametrize("line, field", BAD)
def test_a_bad_value_stops_the_start_naming_the_dataset_and_the_field(node, line, field):
    _bindings(node, f"EGAD1:\n  type: localpath\n  location: reads\n  title: T\n  {line}\n")
    with pytest.raises(datasets.BindingError, match=f"EGAD1: the {field}"):
        datasets.load_file(str(node / "datasets.yaml"), str(node / "data"))


def test_a_bad_value_also_stops_the_export(node, capsys):
    _bindings(node, "EGAD1: {type: localpath, location: reads, title: T, size: 5}\n")
    assert node_keys.main(["export"]) == 1
    assert "EGAD1: the size" in capsys.readouterr().err


def test_a_bad_value_stops_the_page_at_start(node, monkeypatch, tmp_path):
    _start_the_page(monkeypatch, tmp_path)
    _bindings(node, "EGAD1: {type: localpath, location: reads, title: T, data_type: 3}\n")
    with pytest.raises(ui_app.ui_settings.SettingsError, match="EGAD1: the data_type"):
        ui_app.configured_app()


# The detector is the hub's


def test_the_detector_is_the_hubs_as_copied():
    body = open(datasets.data_types.__file__, "rb").read().split(b"\n\n", 1)[1]
    assert hashlib.sha256(body).hexdigest() == (
        "29178e216a566cce5b19632ecfc1c993372b8268f33a5a13c7e08a67f01faba8")


# detect


def detect(capsys, dataset_id):
    code = datasets.main(["detect", dataset_id])
    said = capsys.readouterr()
    return code, said.out, said.err


def test_files_of_one_type_give_the_line_to_write(node, capsys):
    code, out, _ = detect(capsys, "EGAD1")
    assert code == 0
    assert "a.fastq: FASTQ\nb.fastq: FASTQ\n" in out and out.endswith("  data_type: FASTQ\n")


def test_files_of_two_types_give_no_line(node, capsys):
    (node / "data" / "reads" / "c.fa").write_text(FASTA)
    code, out, _ = detect(capsys, "EGAD1")
    assert code == 0 and "c.fa: FASTA" in out and "not all of one type" in out
    assert "data_type:" not in out


def test_an_empty_folder(node, capsys):
    (node / "data" / "empty").mkdir()
    _bindings(node, "EGAD1: {type: localpath, location: empty}\n")
    code, out, _ = detect(capsys, "EGAD1")
    assert code == 0 and out == "EGAD1 has no files.\n"


def test_a_type_no_one_recognizes(node, capsys):
    (node / "data" / "odd").mkdir()
    (node / "data" / "odd" / "x").write_bytes(b"\x00\x01\x02 not a format \xff")
    _bindings(node, "EGAD1: {type: localpath, location: odd}\n")
    code, out, _ = detect(capsys, "EGAD1")
    assert code == 0 and "x: not recognized" in out and "was not recognized" in out
    assert "data_type:" not in out


def test_a_list_is_not_a_type(node, capsys):
    (node / "data" / "odd").mkdir()
    (node / "data" / "odd" / "ids").write_text("one\ntwo\nthree\n")
    _bindings(node, "EGAD1: {type: localpath, location: odd}\n")
    _, out, _ = detect(capsys, "EGAD1")
    assert "ids: not recognized" in out


def test_a_fastq_over_the_limit_cut_in_a_read_is_still_fastq(node, capsys):
    big = node / "data" / "reads" / "big.fastq"
    reads = "".join(READ.format(n=n % 10) for n in range(datasets.READ_LIMIT // 100))
    cut_on = set()
    for shift in range(160):
        # A longer first name moves where the limit falls inside a read.
        text = "@" + "r" * shift + READ.format(n=0)[1:] + reads
        line = text[:datasets.READ_LIMIT].count("\n") % 4
        if line in cut_on:
            continue
        cut_on.add(line)
        big.write_text(text)
        assert big.stat().st_size > datasets.READ_LIMIT
        assert datasets.detect_file(big) == "FASTQ"
    assert cut_on == {0, 1, 2, 3}
    _, out, _ = detect(capsys, "EGAD1")
    assert "big.fastq: FASTQ" in out


def test_a_gzipped_file_is_read_as_bytes(node, capsys):
    (node / "data" / "reads" / "a.fastq").write_bytes(gzip.compress(FASTQ.encode()))
    _, out, _ = detect(capsys, "EGAD1")
    assert "a.fastq: not recognized" in out


def test_only_the_first_mib_is_read(node, monkeypatch):
    asked = []
    real = open

    class Handle:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.handle.close()

        def read(self, size=-1):
            asked.append(size)
            return self.handle.read(size)

    monkeypatch.setattr("builtins.open", lambda path, mode="r", *a, **k: Handle(
        real(path, mode, *a, **k)))
    datasets.detect_file(node / "data" / "reads" / "a.fastq")
    assert asked == [datasets.READ_LIMIT + 1]


def test_an_archive_dataset_is_chosen_from_the_list(node, capsys):
    code, out, _ = detect(capsys, "EGAD3")
    assert code == 0 and "only with a member's token" in out and "BioChef list" in out


def test_a_dataset_that_is_not_in_the_file(node, capsys):
    code, out, err = detect(capsys, "EGAD9")
    assert code == 1 and out == "" and "EGAD9 is not in" in err


def test_a_link_out_of_the_dataset_is_not_read(node, capsys):
    (node / "data" / "other").mkdir()
    (node / "data" / "other" / "x.fa").write_text(FASTA)
    (node / "data" / "reads" / "link.fa").symlink_to(node / "data" / "other" / "x.fa")
    _, out, _ = detect(capsys, "EGAD1")
    assert "link.fa" not in out


def test_detect_shows_no_line_of_a_file(node, capsys):
    (node / "data" / "reads" / "c.fa").write_text(FASTA)
    _, out, err = detect(capsys, "EGAD1")
    for line in (SECRET_LINE, "@read1", "chr1", "IIII"):
        assert line not in out + err


# At start


def test_a_type_the_files_do_not_show_is_warned_of_and_kept(node, caplog):
    _bindings(node, DESCRIBED.replace("data_type: FASTQ", "data_type: VCF"))
    before = (node / "datasets.yaml").read_text()
    with caplog.at_level(logging.WARNING, logger="node.datasets"):
        found = datasets.warn_of_mismatches(str(node / "datasets.yaml"), str(node / "data"))
    assert found == [("EGAD1", "VCF", ["FASTQ"])]
    assert "EGAD1 has data_type VCF" in caplog.text and "FASTQ" in caplog.text
    assert SECRET_LINE not in caplog.text and "@read" not in caplog.text
    assert (node / "datasets.yaml").read_text() == before


def test_a_type_the_files_show_is_not_warned_of(node):
    assert datasets.warn_of_mismatches(str(node / "datasets.yaml"), str(node / "data")) == []


def test_the_start_reads_only_the_first_files_of_a_dataset(node, monkeypatch):
    _bindings(node, DESCRIBED.replace("data_type: FASTQ", "data_type: VCF"))
    for number in range(datasets.FILES_AT_START * 2):
        (node / "data" / "reads" / f"s{number:03}.fastq").write_text(FASTQ)
    read = []
    detect_file = datasets.detect_file
    monkeypatch.setattr(datasets, "detect_file",
                        lambda path: read.append(path) or detect_file(path))
    found = datasets.warn_of_mismatches(str(node / "datasets.yaml"), str(node / "data"))
    assert found == [("EGAD1", "VCF", ["FASTQ"])]
    assert len(read) == datasets.FILES_AT_START
    assert len(datasets.detect_folder(str(node / "data" / "reads"))) > datasets.FILES_AT_START


def test_a_file_that_cannot_be_read_does_not_stop_the_page(node, monkeypatch, tmp_path, caplog):
    def refused(path):
        raise PermissionError(13, "Permission denied", path)

    _start_the_page(monkeypatch, tmp_path)
    _bindings(node, DESCRIBED)
    monkeypatch.setattr(datasets, "detect_file", refused)
    with caplog.at_level(logging.WARNING, logger="node.datasets"):
        assert ui_app.configured_app().state.type_mismatches == []
    assert "EGAD1 could not be checked against its data_type" in caplog.text


def test_files_no_one_recognizes_are_not_a_mismatch(node):
    for name in ("a.fastq", "b.fastq"):
        (node / "data" / "reads" / name).write_text("one\ntwo\n")
    assert datasets.warn_of_mismatches(str(node / "datasets.yaml"), str(node / "data")) == []


def _start_the_page(monkeypatch, tmp_path):
    for name, value in {"BIOCHEF_AUDIT_LOG": tmp_path / "audit.jsonl",
                        "BIOCHEF_EGRESS_MODE": "manual",
                        "BIOCHEF_PASSPORT_REQUIRE_VISA": "ControlledAccessGrants",
                        "BIOCHEF_UI_IDENTITY": "dev", "BIOCHEF_UI_DEV_USER": "dev.user",
                        "BIOCHEF_DATA_SOURCES": "localpath",
                        "BIOCHEF_DB_URL": f"sqlite:///{tmp_path}/agent.db"}.items():
        monkeypatch.setenv(name, str(value))
    for name in ("BIOCHEF_UI_IDENTITY_HEADER", "BIOCHEF_UI_TRUSTED_PROXIES",
                 "BIOCHEF_UI_HOST", "BIOCHEF_UI_PORT", "BIOCHEF_UI_SOCKET",
                 "BIOCHEF_POLICY_ENGINE_URL"):
        monkeypatch.delenv(name, raising=False)
    migrate.upgrade(f"sqlite:///{tmp_path}/agent.db")


def test_the_page_is_told_at_start(node, monkeypatch, tmp_path):
    _start_the_page(monkeypatch, tmp_path)
    _bindings(node, DESCRIBED.replace("data_type: FASTQ", "data_type: VCF"))
    assert ui_app.configured_app().state.type_mismatches == [("EGAD1", "VCF", ["FASTQ"])]


def test_the_page_shows_the_warning(engine, root):  # noqa: F811
    web = client_for(dev_settings(local_root=root, dev_user="j.silva"), bind=engine)
    web.app.state.type_mismatches = [("EGAD1", "VCF", ["FASTQ"])]
    text = web.get("/ui/datasets").text
    assert "EGAD1 has data_type VCF in the config file, and its files look like FASTQ" in text
    assert 'role="alert"' in text

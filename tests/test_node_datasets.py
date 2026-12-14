"""Bindings: under the root, signed, and always behind the config file (6.6)."""

import os

import pytest

import audit
import datasource
from node import datasets, decisions
from node.datasets import BindingError
from node.keys import generate
from store import db, repo
from store.errors import Conflict
from store.states import Action, BindingSource, SubjectType
from tests.store_support import add_version, fresh_database

KEYS = generate()
NODE = "node-a"
VALUE = "https://dac.example.org/datasets/EGAD1"
OTHER_VALUE = "https://dac.example.org/datasets/EGAD1/v2"


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "root"
    (folder / "cohort" / "sub").mkdir(parents=True)
    (folder / "cohort" / "sub" / "reads.vcf").write_text("x")
    (folder / "other").mkdir()
    (folder / "other" / "secret.vcf").write_text("x")
    (tmp_path / "outside").mkdir()
    return str(folder)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    bind = fresh_database(tmp_path)[1]
    with db.writing(bind) as session:
        add_version(session)
    return bind


def page_bind(engine, root, location="cohort", dataset="EGAD1", user="j.silva",
              visa_value=None):
    with db.writing(engine) as session:
        return datasets.bind(session, KEYS, node=NODE, root=root, dataset_id=dataset,
                             location=location, user=user, visa_value=visa_value)


def binding(engine, dataset="EGAD1"):
    with db.reading(engine) as session:
        return repo.dataset_binding(session, dataset)


def about(engine, dataset="EGAD1"):
    with db.reading(engine) as session:
        return repo.decisions_about(session, SubjectType.DATASET_BINDING, dataset)


# The root


@pytest.mark.parametrize("location", ["..", "../outside", "cohort/../..", "/etc",
                                      "/"])
def test_anything_outside_the_root_is_refused(root, location):
    with pytest.raises(BindingError, match="outside the data root"):
        datasets.check_location(root, location)


def test_a_link_out_of_the_root_is_refused(root, tmp_path):
    os.symlink(tmp_path / "outside", os.path.join(root, "escape"))
    with pytest.raises(BindingError, match="outside the data root"):
        datasets.check_location(root, "escape")


def test_a_sibling_that_starts_with_the_roots_name_is_outside(root, tmp_path):
    (tmp_path / "root-other").mkdir()
    with pytest.raises(BindingError, match="outside the data root"):
        datasets.check_location(root, "../root-other")


def test_a_path_with_a_nul_is_refused(root):
    with pytest.raises(BindingError):
        datasets.check_location(root, "cohort\x00")


@pytest.mark.parametrize("location", ["", "   ", None])
def test_a_binding_needs_a_folder(root, location):
    with pytest.raises(BindingError, match="needs a folder"):
        datasets.check_location(root, location)


def test_a_file_or_a_missing_folder_is_not_a_binding(root):
    with pytest.raises(BindingError, match="not a folder"):
        datasets.check_location(root, "cohort/sub/reads.vcf")
    with pytest.raises(BindingError, match="not a folder"):
        datasets.check_location(root, "nowhere")


def test_a_folder_under_the_root_is_fine(root):
    assert datasets.check_location(root, "cohort/sub/").endswith("cohort/sub")


def test_localpath_and_bindings_share_the_one_rule(root):
    assert datasets.resolve_under_root is datasource.resolve_under_root


def test_localpath_still_refuses_what_it_refused(root, tmp_path):
    source = datasource.LocalPathSource(root)
    for spec, message in (("../outside", "resolves outside"), ("a\x00b", "NUL")):
        with pytest.raises(datasource.DataSourceError, match=message):
            source.fetch(None, "input", spec)


# A file in a bound folder


def test_a_file_in_the_dataset_becomes_a_localpath_path(root):
    assert datasets.file_in_binding(root, "cohort", "sub/reads.vcf") == (
        "cohort/sub/reads.vcf")


@pytest.mark.parametrize("relative", ["../other/secret.vcf", "/etc/passwd"])
def test_a_file_cannot_leave_the_datasets_own_folder(root, relative):
    """The neighbouring dataset is under the root too. That is not enough."""
    with pytest.raises(BindingError, match="outside this dataset"):
        datasets.file_in_binding(root, "cohort", relative)


def test_the_result_is_what_localpath_reads(root, tmp_path):
    class Workspace:
        def write_stream(self, name, stream):
            self.data = stream.read()
    workspace = Workspace()
    spec = datasets.file_in_binding(root, "cohort", "sub/reads.vcf")
    datasource.LocalPathSource(root).fetch(workspace, "input", spec)
    assert workspace.data == b"x"


# The config file


def write(tmp_path, text):
    path = tmp_path / "datasets.yaml"
    path.write_text(text)
    return str(path)


def test_a_config_file_loads(root, tmp_path):
    path = write(tmp_path, "EGAD1:\n  type: localpath\n  location: cohort/\n")
    assert datasets.load_file(path, root) == {"EGAD1": ("cohort/", None, "localpath")}


def test_an_sda_binding_names_the_archives_dataset(root, tmp_path):
    path = write(tmp_path, "demo:\n  type: sda\n  location: urn:biochef:demo-reads\n"
                           "  visa_value: urn:biochef:demo-reads\n")
    assert datasets.load_file(path, root)["demo"] == (
        "urn:biochef:demo-reads", "urn:biochef:demo-reads", "sda")
    bad = write(tmp_path, "demo:\n  type: sda\n  location: ../etc\n")
    with pytest.raises(datasets.BindingError, match="archive"):
        datasets.load_file(bad, root)


def test_a_config_file_carries_the_visa_value(root, tmp_path):
    path = write(tmp_path, "EGAD1:\n  type: localpath\n  location: cohort/\n"
                           f"  visa_value: {VALUE}\n")
    assert datasets.load_file(path, root)["EGAD1"].visa_value == VALUE


def test_an_empty_config_file_binds_nothing(root, tmp_path):
    assert datasets.load_file(write(tmp_path, ""), root) == {}


@pytest.mark.parametrize("text,message", [
    ("- a\n", "must map"),
    ("EGAD1: cohort\n", "needs type"),
    ("EGAD1:\n  type: s3\n  location: cohort\n", "needs type"),
    ("EGAD1:\n  type: localpath\n", "needs a folder"),
    ("EGAD1:\n  type: localpath\n  location: ../outside\n", "outside the data root"),
    ("'bad id':\n  type: localpath\n  location: cohort\n", "not a dataset id"),
    ("a: [\n", "cannot be read"),
    ("EGAD1:\n  type: localpath\n  location: cohort\n  visa_value: [1]\n", "is text"),
])
def test_a_bad_config_file_is_refused(root, tmp_path, text, message):
    with pytest.raises(BindingError, match=message):
        datasets.load_file(write(tmp_path, text), root)


def test_a_missing_config_file_is_refused(root, tmp_path):
    with pytest.raises(BindingError, match="cannot be read"):
        datasets.load_file(str(tmp_path / "none.yaml"), root)


def sync(engine, entries):
    with db.writing(engine) as session:
        return datasets.sync(session, KEYS, NODE, {
            dataset: datasets.Entry(entry) if isinstance(entry, str) else entry
            for dataset, entry in entries.items()})


def test_syncing_binds_and_locks(engine):
    sync(engine, {"EGAD1": "cohort"})
    row = binding(engine)
    assert (row.source, row.location, row.bound_by) == ("config", "cohort", "config file")


def test_the_config_wins_over_the_page_and_says_so(engine, root):
    page_bind(engine, root, "other")
    replaced = sync(engine, {"EGAD1": "cohort"})
    assert replaced == [{"dataset_id": "EGAD1",
                         "page": "type localpath, location other, no visa value",
                         "config": "type localpath, location cohort, no visa value",
                         "bound_by": "j.silva"}]
    assert binding(engine).source == "config"
    assert [(row.action, row.user) for row in about(engine)[:2]] == [
        ("bind", "config file"), ("unbind", "config file")]


def test_a_config_binding_that_left_the_file_goes(engine):
    sync(engine, {"EGAD1": "cohort"})
    sync(engine, {})
    assert binding(engine) is None


def test_a_page_binding_the_file_does_not_cover_stays(engine, root):
    page_bind(engine, root)
    assert sync(engine, {}) == []
    assert binding(engine).source == "page"


def trail(tmp_path):
    return [row for row in audit.read(str(tmp_path / "audit.jsonl"))
            if row["event"] == decisions.EVENT_DECISION]


def test_syncing_twice_changes_nothing(engine, tmp_path):
    sync(engine, {"EGAD1": "cohort"})
    decided, events, bound_at = about(engine), trail(tmp_path), binding(engine).bound_at
    assert sync(engine, {"EGAD1": "cohort"}) == []
    assert [row.id for row in about(engine)] == [row.id for row in decided]
    assert trail(tmp_path) == events
    assert binding(engine).bound_at == bound_at


def test_syncing_stores_the_visa_value(engine):
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    assert binding(engine).visa_value == VALUE


def test_a_visa_value_the_file_changed_is_stored(engine):
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    sync(engine, {"EGAD1": datasets.Entry("cohort", OTHER_VALUE)})
    assert binding(engine).visa_value == OTHER_VALUE


def test_a_visa_value_alone_is_enough_for_the_config_to_replace_the_page(engine, root):
    page_bind(engine, root, "cohort", visa_value=VALUE)
    replaced = sync(engine, {"EGAD1": datasets.Entry("cohort", OTHER_VALUE)})
    assert replaced[0]["page"] == f"type localpath, location cohort, visa value {VALUE}"
    assert replaced[0]["config"] == f"type localpath, location cohort, visa value {OTHER_VALUE}"
    assert binding(engine).visa_value == OTHER_VALUE


def test_the_page_agreeing_with_the_file_loses_nothing(engine, root):
    page_bind(engine, root, "cohort", visa_value=VALUE)
    assert sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)}) == []


# What the config file changes is signed, as the page's changes are (#151)


def test_a_new_config_binding_is_signed(engine):
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    [decided] = about(engine)
    assert (decided.action, decided.user) == ("bind", "config file")
    assert decided.subject_hash == datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH)
    assert decided.reason == f"added by the config file: type localpath, location cohort, visa value {VALUE}"


def test_a_changed_visa_value_is_signed_with_both_values(engine):
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    sync(engine, {"EGAD1": datasets.Entry("cohort", OTHER_VALUE)})
    latest = about(engine)[0]
    assert (latest.action, latest.user) == ("bind", "config file")
    assert latest.subject_hash == datasets.binding_hash("cohort", OTHER_VALUE, datasets.LOCALPATH)
    assert latest.reason == (f"changed in the config file: was type localpath, location cohort, visa "
                             f"value {VALUE}, now type localpath, location cohort, visa value "
                             f"{OTHER_VALUE}")


def test_a_changed_location_is_signed_with_both_values(engine):
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    sync(engine, {"EGAD1": datasets.Entry("other", VALUE)})
    latest = about(engine)[0]
    assert latest.action == "bind"
    assert latest.subject_hash == datasets.binding_hash("other", VALUE, datasets.LOCALPATH)
    assert latest.reason == (f"changed in the config file: was type localpath, location cohort, visa "
                             f"value {VALUE}, now type localpath, location other, visa value {VALUE}")
    assert binding(engine).location == "other"


def test_a_binding_that_left_the_file_is_unbound_with_what_went(engine):
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    sync(engine, {})
    latest = about(engine)[0]
    assert (latest.action, latest.user) == ("unbind", "config file")
    assert latest.subject_hash == datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH)
    assert latest.reason == f"left the config file: was type localpath, location cohort, visa value {VALUE}"
    assert binding(engine) is None


def test_a_config_binding_stored_without_a_decision_gets_one_once(engine):
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.CONFIG,
                          type=datasets.LOCALPATH, location="cohort", visa_value=VALUE,
                          bound_by=datasets.CONFIG_USER)
    bound_at = binding(engine).bound_at
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    [decided] = about(engine)
    assert (decided.action, decided.user) == ("bind", "config file")
    assert decided.subject_hash == datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH)
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    assert len(about(engine)) == 1
    assert binding(engine).bound_at == bound_at


def test_a_config_binding_its_latest_bind_does_not_describe_gets_one(engine):
    """Only a bind of these very values vouches for the row."""
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    with db.writing(engine) as session:
        repo.dataset_binding(session, "EGAD1").visa_value = OTHER_VALUE
    sync(engine, {"EGAD1": datasets.Entry("cohort", OTHER_VALUE)})
    latest = about(engine)[0]
    assert latest.action == "bind"
    assert latest.subject_hash == datasets.binding_hash("cohort", OTHER_VALUE, datasets.LOCALPATH)


def test_a_config_binding_whose_latest_decision_is_an_unbind_gets_a_bind(engine):
    config_bound_without_decision(engine)
    with db.writing(engine) as session:
        datasets._signed(session, KEYS, NODE, Action.UNBIND, "EGAD1",
                         "cohort", VALUE, datasets.LOCALPATH, datasets.CONFIG_USER,
                         repo.utcnow())
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    assert [row.action for row in about(engine)] == ["bind", "unbind"]


def test_a_page_binding_the_file_changes_is_unbound_then_bound(engine, root):
    page_bind(engine, root, "other")
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    bind, unbind = about(engine)[:2]
    assert (unbind.action, unbind.subject_hash) == (
        "unbind", datasets.binding_hash("other", None, datasets.LOCALPATH))
    assert (bind.action, bind.user, bind.subject_hash) == (
        "bind", "config file", datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH))
    assert unbind.id < bind.id


def test_a_page_binding_the_file_agrees_with_changes_hands(engine, root):
    page_bind(engine, root, "cohort", visa_value=VALUE)
    assert sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)}) == []
    latest = about(engine)[0]
    assert (latest.action, latest.user) == ("bind", "config file")
    assert latest.subject_hash == datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH)
    assert (binding(engine).source, binding(engine).bound_by) == ("config", "config file")
    assert len(about(engine)) == 2


# From the page


def test_binding_from_the_page_is_signed_and_audited(engine, root, tmp_path):
    page_bind(engine, root, "cohort/")
    row = about(engine)[0]
    signed = decisions.verify(row.object_raw, row.signature, KEYS.signing.public_key())
    assert (signed["action"], signed["user"], signed["subject_id"]) == (
        "bind", "j.silva", "EGAD1")
    assert "cohort/" in signed["reason"]
    assert audit.read(str(tmp_path / "audit.jsonl"))[-1]["user"] == "j.silva"


def test_the_visa_value_is_signed_with_the_binding(engine, root):
    page_bind(engine, root, "cohort", visa_value=VALUE)
    row = about(engine)[0]
    signed = decisions.verify(row.object_raw, row.signature, KEYS.signing.public_key())
    assert VALUE in signed["reason"]
    assert binding(engine).visa_value == VALUE


def test_changing_only_the_visa_value_signs_a_different_hash(engine, root):
    page_bind(engine, root, "cohort", visa_value=VALUE)
    page_bind(engine, root, "cohort", visa_value=OTHER_VALUE)
    first, second = about(engine)[:2]
    assert first.subject_hash != second.subject_hash


def test_a_binding_with_no_visa_value_says_so(engine, root):
    page_bind(engine, root, "cohort")
    assert "no visa value" in about(engine)[0].reason
    assert binding(engine).visa_value is None


def test_unbinding_names_the_visa_value_that_went(engine, root):
    page_bind(engine, root, "cohort", visa_value=VALUE)
    with db.writing(engine) as session:
        datasets.unbind(session, KEYS, node=NODE, dataset_id="EGAD1", user="j.silva")
    assert any(row.action == "unbind" and VALUE in row.reason for row in about(engine))


@pytest.mark.parametrize("value,kept", [
    (None, None), ("", None), ("   ", None), (f"  {VALUE}\n", VALUE),
    ("https://x/a b?c=D", "https://x/a b?c=D"),
])
def test_a_visa_value_is_kept_as_issued(value, kept):
    assert datasets.check_visa_value(value) == kept


@pytest.mark.parametrize("value,message", [
    ("x" * 2049, "at most"), ("a\x00b", "control"), ("a\nb", "control"), (5, "is text"),
])
def test_a_bad_visa_value_is_refused(value, message):
    with pytest.raises(BindingError, match=message):
        datasets.check_visa_value(value)


def test_the_longest_visa_value_is_accepted():
    assert len(datasets.check_visa_value("x" * 2048)) == 2048


def test_the_page_cannot_override_the_config(engine, root):
    sync(engine, {"EGAD1": "cohort"})
    with pytest.raises(Conflict, match="config file"):
        page_bind(engine, root, "other")
    assert binding(engine).location == "cohort"


def test_the_page_cannot_remove_a_config_binding(engine, root):
    sync(engine, {"EGAD1": "cohort"})
    with pytest.raises(Conflict, match="config file"):
        with db.writing(engine) as session:
            datasets.unbind(session, KEYS, node=NODE, dataset_id="EGAD1", user="j.silva")
    assert binding(engine) is not None


def test_outside_the_root_is_refused_from_the_page(engine, root):
    with pytest.raises(BindingError, match="outside the data root"):
        page_bind(engine, root, "../outside")
    assert binding(engine) is None and about(engine) == []


def test_only_a_dataset_a_study_names_can_be_bound(engine, root):
    with pytest.raises(BindingError, match="No pending or approved study"):
        page_bind(engine, root, dataset="EGAD9")


@pytest.mark.parametrize("dataset", ["", "a b", "x" * 129, None])
def test_a_dataset_id_has_a_shape(engine, root, dataset):
    with pytest.raises(BindingError, match="not a dataset id"):
        page_bind(engine, root, dataset=dataset)


def test_rebinding_moves_it_and_signs_again(engine, root):
    page_bind(engine, root, "cohort")
    page_bind(engine, root, "other", user="a.costa")
    assert (binding(engine).location, binding(engine).bound_by) == ("other", "a.costa")
    assert len(about(engine)) == 2


def test_removing_is_signed(engine, root):
    page_bind(engine, root)
    with db.writing(engine) as session:
        datasets.unbind(session, KEYS, node=NODE, dataset_id="EGAD1", user="a.costa")
    assert binding(engine) is None
    assert (about(engine)[0].action, about(engine)[0].user) == ("unbind", "a.costa")


def test_removing_what_is_not_bound_is_refused(engine):
    with pytest.raises(Conflict, match="not bound"):
        with db.writing(engine) as session:
            datasets.unbind(session, KEYS, node=NODE, dataset_id="EGAD1", user="j.silva")


def test_a_failed_binding_writes_no_row_when_the_trail_is_down(engine, root, monkeypatch,
                                                               tmp_path):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "no" / "such" / "file"))
    with pytest.raises(audit.AuditError):
        page_bind(engine, root)
    assert binding(engine) is None


# Rule 6.2.10: a refusal leaves the store as it was, even for a caller that
# catches the error and commits.


def snapshot(engine):
    """Every binding and every decision about one."""
    with db.reading(engine) as session:
        rows = []
        for row in repo.dataset_bindings(session):
            rows.append((row.dataset_id, row.source, row.location, row.visa_value,
                         row.bound_by, row.bound_at))
        for dataset in ("EGAA1", "EGAD1"):
            rows += [(row.id, row.action, row.user) for row in
                     repo.decisions_about(session, SubjectType.DATASET_BINDING,
                                          dataset)]
        return rows


def caught_and_committed(engine, call):
    with db.writing(engine) as session:
        try:
            call(session)
        except decisions.DecisionError:
            pass
        else:
            pytest.fail("the call was not refused")


def test_a_refused_bind_caught_and_committed_changes_nothing(engine, root):
    page_bind(engine, root, "other")
    before = snapshot(engine)
    caught_and_committed(engine, lambda session: datasets.bind(
        session, KEYS, node=NODE, root=root, dataset_id="EGAD1",
        location="cohort", user=""))
    assert snapshot(engine) == before


def test_a_refused_unbind_caught_and_committed_changes_nothing(engine, root):
    page_bind(engine, root)
    before = snapshot(engine)
    caught_and_committed(engine, lambda session: datasets.unbind(
        session, KEYS, node=NODE, dataset_id="EGAD1", user=""))
    assert snapshot(engine) == before


def test_a_refused_sync_caught_and_committed_changes_nothing(engine, root,
                                                             monkeypatch):
    """The config binding of EGAA1 comes first and would go before the unbind
    of EGAD1 found no trail."""
    sync(engine, {"EGAA1": "cohort"})
    page_bind(engine, root, "other")
    before = snapshot(engine)
    monkeypatch.delenv("BIOCHEF_AUDIT_LOG")
    caught_and_committed(engine, lambda session: datasets.sync(
        session, KEYS, NODE, {"EGAD1": datasets.Entry("cohort")}))
    assert snapshot(engine) == before


def page_bound_without_decision(engine, location, visa_value=None):
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.PAGE,
                          type=datasets.LOCALPATH, location=location,
                          visa_value=visa_value, bound_by="j.silva")


def config_bound_without_decision(engine):
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.CONFIG,
                          type=datasets.LOCALPATH, location="cohort", visa_value=VALUE,
                          bound_by=datasets.CONFIG_USER)


@pytest.mark.parametrize("before,entries", [
    (None, {"EGAD1": datasets.Entry("cohort", VALUE)}),
    ("config", {"EGAD1": datasets.Entry("cohort", OTHER_VALUE)}),
    ("config", {"EGAD1": datasets.Entry("other", VALUE)}),
    ("config", {}),
    ("unvouched", {"EGAD1": datasets.Entry("cohort", VALUE)}),
    ("page-other", {"EGAD1": datasets.Entry("cohort", VALUE)}),
    ("page-same", {"EGAD1": datasets.Entry("cohort", VALUE)}),
], ids=["added", "visa-value", "location", "left", "unvouched", "page-replaced",
        "page-taken"])
def test_a_sync_refused_before_signing_changes_nothing(engine, root, monkeypatch,
                                                       before, entries):
    if before == "config":
        sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    elif before == "unvouched":
        config_bound_without_decision(engine)
    elif before == "page-other":
        page_bound_without_decision(engine, "other")
    elif before == "page-same":
        page_bound_without_decision(engine, "cohort", VALUE)
    snapshot_before = snapshot(engine)
    monkeypatch.delenv("BIOCHEF_AUDIT_LOG")
    caught_and_committed(engine, lambda session: datasets.sync(
        session, KEYS, NODE, entries))
    assert snapshot(engine) == snapshot_before


@pytest.mark.parametrize("refused,before,entries", [
    ("unbind", "config", {}),
    ("unbind", "page-other", {"EGAD1": datasets.Entry("cohort", VALUE)}),
    ("bind", "page-other", {"EGAD1": datasets.Entry("cohort", VALUE)}),
    ("bind", "unvouched", {"EGAD1": datasets.Entry("cohort", VALUE)}),
])
def test_the_sync_asks_before_it_signs(engine, root, monkeypatch, refused, before,
                                       entries):
    """Each decision the sync needs is checked first, so a refusal of any one of
    them leaves the store as it was (rule 6.2.10)."""
    if before == "config":
        sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    elif before == "unvouched":
        config_bound_without_decision(engine)
    else:
        page_bound_without_decision(engine, "other")
    snapshot_before = snapshot(engine)
    check = decisions.check

    def refusing(**fields):
        if fields["action"].value == refused:
            raise decisions.DecisionError("refused")
        return check(**fields)

    monkeypatch.setattr(decisions, "check", refusing)
    caught_and_committed(engine, lambda session: datasets.sync(
        session, KEYS, NODE, entries))
    assert snapshot(engine) == snapshot_before


# The binding's type is part of what a decision signs (#153)


def test_bindings_that_differ_only_in_type_hash_differently():
    assert (datasets.binding_hash("cohort", VALUE, "sda")
            != datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH))


@pytest.mark.parametrize("function", [datasets.binding_hash, datasets._describe])
def test_the_type_has_no_default_so_a_caller_cannot_forget_it(function):
    with pytest.raises(TypeError):
        function("cohort", VALUE)


def test_an_entry_from_the_file_is_localpath_unless_it_says_otherwise():
    assert datasets.Entry("cohort", VALUE).type == datasets.LOCALPATH


def stored_as(engine, kind, location="cohort", visa_value=VALUE):
    """A config binding as a store would hold it with another type."""
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.CONFIG,
                          type=kind, location=location, visa_value=visa_value,
                          bound_by=datasets.CONFIG_USER, now=repo.utcnow())


def test_a_binding_stored_with_another_type_is_seen_as_changed(engine):
    stored_as(engine, "sda")
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    latest = about(engine)[0]
    assert latest.action == "bind"
    assert latest.reason == (f"changed in the config file: was type sda, location "
                             f"cohort, visa value {VALUE}, now type localpath, "
                             f"location cohort, visa value {VALUE}")
    assert latest.subject_hash == datasets.binding_hash("cohort", VALUE, "localpath")
    assert binding(engine).type == "localpath"


def test_a_type_change_over_a_page_binding_follows_the_page_rule(engine):
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.PAGE,
                          type="sda", location="cohort", visa_value=VALUE,
                          bound_by="j.silva", now=repo.utcnow())
    replaced = sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    assert replaced == [{"dataset_id": "EGAD1",
                         "page": f"type sda, location cohort, visa value {VALUE}",
                         "config": f"type localpath, location cohort, visa value {VALUE}",
                         "bound_by": "j.silva"}]
    unbind, bind = about(engine)[1], about(engine)[0]
    assert unbind.subject_hash == datasets.binding_hash("cohort", VALUE, "sda")
    assert bind.subject_hash == datasets.binding_hash("cohort", VALUE, "localpath")
    assert binding(engine).source == "config"


# Decisions signed before the hash covered the type


def _old_hash(location, visa_value):
    import hashlib
    data = decisions.canonical({"location": location, "visa_value": visa_value})
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _old_decision(engine, user):
    with db.writing(engine) as session:
        decisions.decide(session, KEYS, node=NODE,
                         subject_type=SubjectType.DATASET_BINDING, subject_id="EGAD1",
                         subject_hash=_old_hash("cohort", VALUE), action=Action.BIND,
                         user=user, at=repo.utcnow(), reason="location cohort")


def test_a_config_binding_signed_the_old_way_gets_its_bind_once(engine, tmp_path):
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.CONFIG,
                          type="localpath", location="cohort", visa_value=VALUE,
                          bound_by=datasets.CONFIG_USER, now=repo.utcnow())
    _old_decision(engine, datasets.CONFIG_USER)
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    sync(engine, {"EGAD1": datasets.Entry("cohort", VALUE)})
    latest, old = about(engine)
    assert latest.reason == ("in the config file, recorded now: type localpath, "
                             f"location cohort, visa value {VALUE}")
    assert latest.subject_hash == datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH)
    assert old.subject_hash == _old_hash("cohort", VALUE)


def test_a_page_binding_signed_the_old_way_keeps_working(engine, root, tmp_path):
    from ui.views import events_without_decision
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.PAGE,
                          type="localpath", location="cohort", visa_value=VALUE,
                          bound_by="j.silva", now=repo.utcnow())
    _old_decision(engine, "j.silva")
    assert sync(engine, {}) == []
    assert len(about(engine)) == 1 and binding(engine).source == "page"
    with db.reading(engine) as session:
        assert events_without_decision(session, audit.read(
            str(tmp_path / "audit.jsonl"))) == []
    with db.writing(engine) as session:
        datasets.unbind(session, KEYS, node=NODE, dataset_id="EGAD1", user="a.costa")
    assert about(engine)[0].subject_hash == datasets.binding_hash("cohort", VALUE, datasets.LOCALPATH)


def test_a_binding_that_left_the_file_is_unbound_with_its_own_type(engine):
    stored_as(engine, "sda")
    sync(engine, {})
    latest = about(engine)[0]
    assert latest.action == "unbind"
    assert latest.subject_hash == datasets.binding_hash("cohort", VALUE, "sda")
    assert latest.reason.startswith("left the config file: was type sda, ")


def test_unbinding_from_the_page_signs_the_stored_type(engine):
    with db.writing(engine) as session:
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.PAGE,
                          type="sda", location="cohort", visa_value=VALUE,
                          bound_by="j.silva", now=repo.utcnow())
        datasets.unbind(session, KEYS, node=NODE, dataset_id="EGAD1", user="a.costa")
    assert about(engine)[0].subject_hash == datasets.binding_hash("cohort", VALUE, "sda")

"""A study is named on the page by the name its version carries (SPEC.md 6.7)."""

import json

import pytest

from store import db, repo, seed
from store.fixtures import mock
from store.models import Study
from tests.store_support import fresh_database
from tests.ui_support import KEYS, client_for, dev_settings

NAME = "Rare variants in heart disease"
HEADING = f"{NAME} · cardio-p"


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    """Seed the mock data, with a name in the versions asked for.

    A stored version cannot change, so the name goes in as the seed writes it.
    """
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    plain = seed._bytes

    def seed_with(numbers, name):
        def with_name(document):
            if document.get("study_id") == mock.CARDIO and document.get("version") in numbers:
                document = {**document, "name": name}
            return plain(document)
        monkeypatch.setattr(seed, "_bytes", with_name)
        engine = fresh_database(tmp_path)[1]
        seed.seed(engine, keys=KEYS)
        return engine
    return seed_with


def page(bind, path):
    client = client_for(dev_settings(node_name=mock.NODE), bind=bind)
    response = client.get(path)
    assert response.status_code == 200
    return response.text


def pending_workflow(bind):
    with db.reading(bind) as session:
        return next(row.id for row in repo.pending_workflow_versions(session)
                    if row.version == "1.4.0")


def test_a_named_study_shows_its_name_on_every_page(seeded):
    bind = seeded({2, 3}, NAME)
    assert f"{HEADING} · v3" in page(bind, "/ui/inbox")
    assert f"{HEADING} · v2" in page(bind, "/ui/studies")
    assert f"{HEADING} · v2" in page(bind, f"/ui/studies/{mock.CARDIO}")
    assert HEADING in page(bind, f"/ui/workflows/{pending_workflow(bind)}")
    assert HEADING in page(bind, "/ui/requests")


@pytest.mark.parametrize("path", ["/ui/inbox", f"/ui/studies/{mock.CARDIO}"])
def test_the_whole_id_is_under_a_heading_that_has_only_its_start(seeded, path):
    whole = f'Study id <span class="mono break-all">{mock.CARDIO}</span>'
    assert whole in page(seeded({2, 3}, NAME), path)


def test_a_heading_that_has_the_whole_id_does_not_repeat_it(seeded):
    assert "Study id" not in page(seeded(set(), NAME), f"/ui/studies/{mock.CARDIO}")


def test_each_version_has_its_own_heading(seeded):
    bind = seeded({2}, NAME)
    with db.reading(bind) as session:
        v1 = repo.study_version_named(session, mock.CARDIO, 1)
        v2 = repo.study_version_named(session, mock.CARDIO, 2)
        assert repo.study_heading(session, v1) == "cardio-pt · CARDIO-PT cohort"
        assert repo.study_heading(session, v2) == HEADING


def test_a_name_with_html_is_text(seeded):
    bind = seeded({2, 3}, "<b>bold</b>")
    text = page(bind, "/ui/studies")
    assert "&lt;b&gt;bold&lt;/b&gt; · cardio-p" in text
    assert "<b>bold</b>" not in text


def test_a_name_that_reorders_text_is_not_shown(seeded):
    bind = seeded({2, 3}, "Rare \u202evariants")
    text = page(bind, "/ui/studies")
    assert "\u202e" not in text
    assert "cardio-pt · CARDIO-PT cohort · v2" in text


def test_a_title_comes_first(seeded):
    bind = seeded({2}, NAME)
    with db.writing(bind) as session:
        session.get(Study, mock.CARDIO).title = "CARDIO-PT"
        v2 = repo.study_version_named(session, mock.CARDIO, 2)
        assert repo.study_heading(session, v2) == "CARDIO-PT"


def add(session, study_id, raw, goal="Goal line"):
    return repo.add_study_version(
        session, study_id=study_id, version=1, digest=f"sha256:{study_id[-4:]}",
        raw=raw, goal=goal, proposer="m-01", members=[], nodes=[], datasets=[],
        output_rules={})


def named(name):
    return json.dumps({"name": name}).encode()


def test_two_studies_with_the_same_name_are_told_apart(tmp_path):
    engine = fresh_database(tmp_path)[1]
    with db.writing(engine) as session:
        first = add(session, "sha256:2b9e41c0" + "0" * 56, named(NAME))
        second = add(session, "sha256:7f30aa12" + "1" * 56, named(NAME))
        assert repo.study_heading(session, first) == f"{NAME} · 2b9e41c0"
        assert repo.study_heading(session, second) == f"{NAME} · 7f30aa12"


@pytest.mark.parametrize("raw", [
    named(""), named("   "), named("x" * 201), named("two\nlines"),
    named("tab\there"), named("zero\u200bwidth"), named("line\u2028sep"),
    named(7), named(None), json.dumps({}).encode(), b"not json", b"[1]",
    pytest.param(b'{"name": "deep", "more": ' + b"[" * 200_000 + b"]" * 200_000 + b"}",
                 id="nested too deep to read"),
])
def test_without_a_usable_name_the_heading_stays_as_it_was(tmp_path, raw):
    engine = fresh_database(tmp_path)[1]
    with db.writing(engine) as session:
        version = add(session, "st", raw)
        assert repo.study_heading(session, version) == "st · Goal line"


def test_a_name_of_200_characters_is_used(tmp_path):
    engine = fresh_database(tmp_path)[1]
    with db.writing(engine) as session:
        version = add(session, "st", named("x" * 200))
        assert repo.study_heading(session, version) == f"{'x' * 200} · st"

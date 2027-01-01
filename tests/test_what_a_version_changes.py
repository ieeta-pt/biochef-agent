"""What the page says of a new version of a study: until when, on what data, and with whom.

Every version is approved by hand, so whoever approves one reads what it changes from the one
approved before, and that its workflows are the ones this node read already.
"""

import re
from datetime import datetime, timezone

import pytest

from node import review
from store import db, repo
from tests.store_support import fresh_database
from tests.ui_support import KEYS, client_for, dev_settings

JUNE = datetime(2027, 6, 30, 23, 59, 59, tzinfo=timezone.utc)
SEPTEMBER = datetime(2027, 9, 30, 23, 59, 59, tzinfo=timezone.utc)
RULES = {"aggregates_only": True, "min_count": 10}
NODES = [{"node": "silo-a", "datasets": ["exomes"]}, {"node": "silo-b", "datasets": ["genomes"]}]


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    return fresh_database(tmp_path)[1]


def add(session, number, *, members=("m-01",), ends_at=JUNE, datasets=("exomes",), nodes=NODES,
        goal="Rare variants", rules=RULES):
    row = repo.add_study_version(
        session, study_id="st", version=number, digest=f"sha256:v{number}",
        raw=f'{{"version": {number}}}'.encode(), goal=goal, proposer="m-01",
        members=[{"member": member} for member in members], nodes=nodes,
        datasets=list(datasets), output_rules=rules, ends_at=ends_at)
    for member in members:
        repo.add_member_key(session, study_version_id=row.id, member=member, ls_aai_id=member,
                            signing_key={"kty": "EC", "x": member}, result_key=f"age1{member}",
                            binding_token="t")
        session.flush()
        repo.mark_identity_verified(session, row.id, member, {"sub": member, "name": member})
    return row


def add_workflow(session, version, digest="sha256:same"):
    return repo.add_workflow_version(session, study_version_id=version.id, digest=digest,
                                     raw=b'{"nodes": [], "edges": []}', steps=[])


def approve(session, version):
    review.approve_study(session, KEYS, node="silo-a", version_id=version.id, user="dm",
                         dac_confirmed=True)


def second(engine, **changes):
    """Version 1 approved, version 2 waiting: its card, and its own page."""
    with db.writing(engine) as session:
        approve(session, add(session, 1))
        version = add(session, 2, **changes).id
    client = client_for(dev_settings(node_name="silo-a", dev_user="dm"), bind=engine)
    card = re.search(r"Replaces approved v1\.[^<]*", client.get("/ui/inbox").text).group(0)
    return card, client.get(f"/ui/inbox/study/{version}").text


def test_a_new_study_says_what_it_is_for_and_when_it_ends(engine):
    with db.writing(engine) as session:
        add(session, 1)
    text = client_for(dev_settings(node_name="silo-a", dev_user="dm"), bind=engine).get("/ui/inbox").text
    assert "New study. 1 member, 2 nodes. Ends 30 Jun 2027." in text
    assert re.search(r"What it is for</h3>\s*<span[^>]*>Rare variants</span>", text)
    assert re.search(r"Study ends</h3>\s*<span[^>]*>30 Jun 2027</span>", text)
    assert "instead of" not in text and "In v1" not in text


def test_a_later_end_is_said_on_the_card_and_on_the_page(engine):
    card, page = second(engine, ends_at=SEPTEMBER)
    assert card == "Replaces approved v1. Ends 30 Sep 2027 instead of 30 Jun 2027."
    assert re.search(r"Study ends · changed</h3>\s*<span[^>]*>30 Sep 2027</span>\s*"
                     r"<span[^>]*text-warn[^>]*>In v1: 30 Jun 2027</span>", page)


@pytest.mark.parametrize(("ends_at", "now", "before"), [
    (JUNE.replace(hour=18, minute=0, second=0), "30 Jun 2027 18:00", "30 Jun 2027 23:59"),
    (JUNE.replace(second=0), "30 Jun 2027 23:59:00", "30 Jun 2027 23:59:59"),
    (None, "no date", "30 Jun 2027")])
def test_two_ends_on_the_same_day_are_told_apart(engine, ends_at, now, before):
    card, page = second(engine, ends_at=ends_at)
    assert card == f"Replaces approved v1. Ends {now} instead of {before}."
    assert re.search(rf"Study ends · changed</h3>\s*<span[^>]*>{now}</span>\s*"
                     rf"<span[^>]*text-warn[^>]*>In v1: {before}</span>", page)


def test_data_and_nodes_added_and_removed_are_said(engine):
    card, page = second(engine, datasets=("genomes", "phenotypes"), nodes=[
        {"node": "silo-a", "datasets": ["genomes", "phenotypes"]},
        {"node": "silo-c", "datasets": ["exomes"]}])
    assert card == ("Replaces approved v1. 2 datasets added here, 1 dataset removed here, "
                    "1 node added, 1 node removed.")
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))
    for said in ("+ genomes · new", "+ phenotypes · new", "− exomes · removed",
                 "+ silo-c · new", "− silo-b · removed"):
        assert said in text


def test_the_goal_members_and_rules_are_said_after_the_end(engine):
    card, page = second(engine, goal="Something else", members=("m-01", "m-02"),
                        ends_at=SEPTEMBER, rules={**RULES, "min_count": 5})
    assert card == ("Replaces approved v1. Ends 30 Sep 2027 instead of 30 Jun 2027. "
                    "What it is for changed. 1 member added, 1 output rule changed.")
    assert re.search(r"What it is for · changed</h3>\s*<span[^>]*>Something else</span>\s*"
                     r"<span[^>]*>In v1: Rare variants</span>", page)


def test_a_version_that_changes_nothing_here_says_no_more(engine):
    card, page = second(engine)
    assert card == "Replaces approved v1."
    assert "· changed" not in page and "In v1" not in page


@pytest.mark.parametrize(("then", "said"), [
    ("approved", True), ("refused", False), ("withdrawn", False), ("waiting", False)])
def test_a_workflow_approved_in_the_version_before_is_said_to_be_the_same(engine, then, said):
    with db.writing(engine) as session:
        first = add(session, 1)
        approve(session, first)
        workflow = add_workflow(session, first)
        own = workflow.id
        if then in ("approved", "withdrawn"):
            review.approve_workflow(session, KEYS, node="silo-a", workflow_id=workflow.id, user="dm")
        if then == "withdrawn":
            review.withdraw_workflow(session, KEYS, node="silo-a", workflow_id=workflow.id, user="dm")
        if then == "refused":
            review.refuse_workflow(session, KEYS, node="silo-a", workflow_id=workflow.id, user="dm")
        newer = add(session, 2)
        approve(session, newer)
        again = add_workflow(session, newer).id
        other = add_workflow(session, newer, "sha256:other").id
    client = client_for(dev_settings(node_name="silo-a", dev_user="dm"), bind=engine)
    today = f"{datetime.now(timezone.utc):%-d %b}"
    assert (f"The same workflow this node approved under v1 on {today}."
            in client.get("/ui/inbox").text) is said
    page = client.get(f"/ui/workflows/{again}").text
    assert (f"This node approved the same workflow, with the same tools and parameter values, "
            f"under v1 on {today}." in page) is said
    assert ("There is no approved version of this workflow" in page) is not said
    # Nor of another workflow, nor of the one that was approved itself.
    for one in (other, own):
        assert "There is no approved version of this workflow" in client.get(f"/ui/workflows/{one}").text


def test_the_page_says_it_is_the_same_also_when_it_compares_with_another(engine):
    step = {"id": "count-1", "repo": "tools/count", "digest": "sha256:" + "a" * 64}
    with db.writing(engine) as session:
        first = add(session, 1)
        approve(session, first)
        kept = repo.add_workflow_version(session, study_version_id=first.id, digest="sha256:same",
                                         raw=b'{"a": 1}', steps=[step], name="Counts", version="1.0")
        review.approve_workflow(session, KEYS, node="silo-a", workflow_id=kept.id, user="dm")
        newer = add(session, 2)
        approve(session, newer)
        later = repo.add_workflow_version(
            session, study_version_id=newer.id, digest="sha256:later", raw=b'{"b": 1}',
            steps=[{**step, "digest": "sha256:" + "b" * 64}], name="Counts", version="1.1")
        review.approve_workflow(session, KEYS, node="silo-a", workflow_id=later.id, user="dm")
        again = repo.add_workflow_version(session, study_version_id=newer.id, digest="sha256:same",
                                          raw=b'{"a": 1}', steps=[step], name="Counts",
                                          version="1.0").id
    client = client_for(dev_settings(node_name="silo-a", dev_user="dm"), bind=engine)
    page = client.get(f"/ui/workflows/{again}").text
    assert "What changed since" in page
    assert "This node approved the same workflow, with the same tools and parameter values, under v1" in page

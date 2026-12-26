"""The Run screen (mock 05), in both egress modes."""

import re

import pytest

import audit
from store import db, repo, seed
from store.fixtures import mock
from node import egress
from store.states import EgressState, MessageKind, SubjectType, Verdict
from tests.store_support import NOW, fresh_database
from tests.ui_support import KEYS, client_for, dev_settings


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    bind = fresh_database(tmp_path)[1]
    seed.seed(bind, keys=KEYS)
    return bind


def web(engine, mode="airlock"):
    return client_for(dev_settings(node_name=mock.NODE, dev_user="j.silva",
                                   egress_mode=mode), bind=engine)


def post(client, path):
    page = client.get("/ui/inbox").text
    token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
    return client.post(path, headers={"X-CSRF-Token": token})


def to_review(engine, run_id="run_8e90", state="COMPLETE"):
    """A run of a request, waiting for a person, in a store seeded for airlock."""
    with db.writing(engine) as session:
        repo.save_run(session, run_id, state=state, egress_files=list(mock.OUTPUT_FILES))
        repo.set_egress_state(session, run_id, EgressState.RULES_PENDING)
        repo.set_egress_state(session, run_id, EgressState.AWAITING_REVIEW)


def test_the_header_of_the_mock(engine):
    text = web(engine).get("/ui/runs/run_8f21").text
    assert "Run of req_8f21" in text
    assert "requested by Rui Matos" in text
    assert "cardio-pt · CARDIO-PT cohort · v2" in text and "gwas-qc · 1.3.2" in text
    assert ">COMPLETE<" in text and "Waiting for the airlock" in text


def test_the_steps_strip(engine):
    text = web(engine).get("/ui/runs/run_8f21").text
    for name in mock.STEP_MINUTES:
        assert name in text
    assert "COMPLETE · 47 min" in text


def test_the_steps_are_joined_by_arrows(engine):
    """Mock 05 draws an arrow from each step to the next, and none before the first."""
    client = web(engine)
    four = client.get("/ui/runs/run_8f21").text
    assert four.count('<svg width="28" height="10"') == len(mock.STEP_MINUTES) - 1
    assert four.index('<svg width="28"') > four.index("qc_samples")
    assert four.index('<svg width="28"') < four.index("qc_variants")
    one = client.get("/ui/runs/run_8e90").text
    assert "<svg width=\"28\"" not in one, "one step has nothing to point to"


def test_the_seed_has_a_run_waiting_for_the_agents_own_review(engine):
    """A node with no airlock must be demonstrable without editing the database."""
    manual = web(engine, "manual")
    text = manual.get("/ui/runs/run_7c04").text
    assert "Waiting for your review" in text
    assert "Release 2 files and sign" in text and "Withhold and sign" in text
    # And the airlock one is where it was: the manual node has no button there.
    assert "Release 2 files" not in manual.get("/ui/runs/run_8f21").text
    assert "Waiting for the TRE&#39;s decision" in web(engine).get("/ui/runs/run_8f21").text


def test_the_airlock_stages(engine):
    text = web(engine).get("/ui/runs/run_8f21").text
    assert "2 · TRE airlock" in text and "Handed to the airlock" in text
    assert "Waiting for the TRE&#39;s decision" in text
    assert "2 files pass, 1 held back" in text


def test_the_file_table_with_held_back_rows_in_warn_colours(engine):
    text = web(engine).get("/ui/runs/run_8f21").text
    assert "assoc_summary.tsv" in text and "1.8 MB" in text
    assert "held back · type not allowed by the study" in text
    assert '<tr class="bg-warn-soft">' in text


def test_airlock_mode_has_no_review_buttons(engine):
    text = web(engine).get("/ui/runs/run_8f21").text
    assert "Release" not in text and "Withhold" not in text


def test_manual_mode_offers_the_review(engine):
    to_review(engine)
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "Release 2 files and sign" in text and "Withhold and sign" in text
    assert "2 · Review in the agent" in text and "Waiting for your review" in text


def test_a_release_from_the_page(engine, tmp_path):
    to_review(engine)
    client = web(engine, "manual")
    response = post(client, "/ui/_/runs/run_8e90/release")
    assert response.headers["hx-redirect"] == "/ui/runs/run_8e90"
    text = client.get("/ui/runs/run_8e90").text
    assert "Released by j.silva" in text and "Undo before the next poll" in text
    assert audit.read(str(tmp_path / "audit.jsonl"))[-1]["action"] == "release"


def test_a_withholding_from_the_page(engine):
    to_review(engine)
    client = web(engine, "manual")
    post(client, "/ui/_/runs/run_8e90/withhold")
    text = client.get("/ui/runs/run_8e90").text
    assert "The requester gets no result from this node." in text
    with db.reading(engine) as session:
        assert repo.get_run(session, "run_8e90").retain_until is not None


def test_undo_of_a_release_from_the_page(engine):
    to_review(engine)
    client = web(engine, "manual")
    post(client, "/ui/_/runs/run_8e90/release")
    path = re.search(r"/ui/_/decisions/\d+/undo", client.get("/ui/runs/run_8e90").text).group(0)
    assert post(client, path).headers["hx-refresh"] == "true"
    assert "Release 2 files and sign" in client.get("/ui/runs/run_8e90").text


def test_no_undo_once_the_poll_has_claimed_the_release(engine):
    to_review(engine)
    client = web(engine, "manual")
    post(client, "/ui/_/runs/run_8e90/release")
    with db.writing(engine) as session:
        for row in repo.unposted_decisions(session):
            repo.claim_for_posting(session, row.id)
    text = client.get("/ui/runs/run_8e90").text
    assert "Released by j.silva" in text
    assert "Undo before the next poll" not in text


def test_airlock_mode_refuses_a_release_past_the_page(engine):
    response = post(web(engine), "/ui/_/runs/run_8f21/release")
    assert response.status_code == 409 and "airlock" in response.text
    with db.reading(engine) as session:
        assert repo.get_run(session, "run_8f21").egress_state == "awaiting_airlock"


def test_cancel_is_there_only_while_it_means_something(engine):
    assert ">Cancel run</button>" in web(engine).get("/ui/runs/run_8e90").text
    assert ">Cancel run</button>" not in web(engine).get("/ui/runs/run_8f21").text


def test_cancel_sets_the_flag_and_records_who(engine):
    client = web(engine)
    post(client, "/ui/_/runs/run_8e90/cancel")
    with db.reading(engine) as session:
        assert repo.get_run(session, "run_8e90").cancel_requested is True
        row = repo.decisions_about(session, SubjectType.RUN, "run_8e90")[0]
    assert (row.action, row.user) == ("cancel", "j.silva")
    assert "Cancelling" in client.get("/ui/runs/run_8e90").text


def test_a_finished_run_cannot_be_cancelled(engine):
    assert post(web(engine), "/ui/_/runs/run_8f21/cancel").status_code == 409


def test_the_log_polls_only_while_the_run_is_active(engine):
    client = web(engine)
    live = client.get("/ui/_/runs/run_8e90/tab/logs").text
    assert 'hx-trigger="every 2s"' in live and "data-live" in live
    done = client.get("/ui/_/runs/run_8f21/tab/logs").text
    assert "every 2s" not in done


def test_a_log_is_text(engine):
    with db.writing(engine) as session:
        repo.save_run(session, "run_8f21", state="COMPLETE",
                      log_stdout="<script>alert(1)</script>")
    text = web(engine).get("/ui/_/runs/run_8f21/tab/logs").text
    assert "<script>alert" not in text and "&lt;script&gt;" in text


def test_a_step_log_waits_for_the_run_to_end(engine):
    text = web(engine).get("/ui/_/runs/run_8e90/tab/logs?log=summarise").text
    assert "Per step logs exist only after the run ends." in text


def test_a_step_log_is_shown(engine):
    with db.writing(engine) as session:
        repo.save_run(session, "run_8f21", state="COMPLETE",
                      node_logs={"assoc": {"stdout": "3 tests", "stderr": ""}})
    assert "3 tests" in web(engine).get("/ui/_/runs/run_8f21/tab/logs?log=assoc").text


def test_logs_download_as_a_file(engine):
    response = web(engine).get("/ui/runs/run_8f21/download/log")
    assert "attachment" in response.headers["content-disposition"]
    assert "fixture log" in response.text


def test_the_manifest_while_the_workspace_is_kept(engine, tmp_path):
    path = tmp_path / "run.json"
    path.write_text('{"runner": "apptainer"}')
    with db.writing(engine) as session:
        repo.save_run(session, "run_8f21", state="COMPLETE", manifest_path=str(path))
    client = web(engine)
    assert "apptainer" in client.get("/ui/_/runs/run_8f21/tab/manifest").text
    response = client.get("/ui/runs/run_8f21/download/run.json")
    assert response.json() == {"runner": "apptainer"}


def test_a_manifest_that_is_gone_says_so(engine):
    client = web(engine)
    assert "run.json is not available" in client.get("/ui/_/runs/run_8f21/tab/manifest").text
    assert client.get("/ui/runs/run_8f21/download/run.json").status_code == 404


def test_a_link_cannot_stand_in_for_the_manifest(engine, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("secret")
    link = tmp_path / "run.json"
    link.symlink_to(secret)
    with db.writing(engine) as session:
        repo.save_run(session, "run_8f21", state="COMPLETE", manifest_path=str(link))
    assert "secret" not in web(engine).get("/ui/_/runs/run_8f21/tab/manifest").text


def test_an_unknown_run_or_tab_is_a_404(engine):
    client = web(engine)
    assert client.get("/ui/runs/nobody").status_code == 404
    assert client.get("/ui/_/runs/run_8f21/tab/nonsense").status_code == 404


def test_requests_link_to_the_run(engine):
    client = web(engine)
    text = client.get("/ui/requests?selected=req_8f21").text
    assert 'href="/ui/runs/run_8f21"' in text and "Open the run" in text
    assert 'href="/ui/runs/run_8f21"' in client.get(
        f"/ui/_/studies/{mock.CARDIO}/tab/requests").text


def test_a_run_from_the_plain_api_has_no_request(engine):
    with db.writing(engine) as session:
        repo.save_run(session, "run_api", state="COMPLETE")
    text = web(engine).get("/ui/runs/run_api").text
    assert "Not from a study request" in text


def test_a_withholding_shows_its_notice_waiting(engine):
    to_review(engine)
    client = web(engine, "manual")
    post(client, "/ui/_/runs/run_8e90/withhold")
    text = client.get("/ui/runs/run_8e90").text
    assert "A notice that the result was withheld is signed" in text
    assert "Notice waiting to be sent" in text


def unverified_review(engine):
    files = [{**row, "unverified": ["min_count"] if row["verdict"] == "pass" else []}
             for row in mock.OUTPUT_FILES]
    with db.writing(engine) as session:
        repo.save_run(session, "run_8e90", state="COMPLETE", egress_files=files)
        repo.set_egress_state(session, "run_8e90", EgressState.RULES_PENDING)
        repo.set_egress_state(session, "run_8e90", EgressState.AWAITING_REVIEW)


def post_form(client, path, **data):
    page = client.get("/ui/inbox").text
    token = re.search(r'name="csrf-token" content="([^"]+)"', page).group(1)
    return client.post(path, data=data, headers={"X-CSRF-Token": token})


def test_the_page_says_what_was_not_verified(engine):
    unverified_review(engine)
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "Not verified: min_count." in text
    assert "min_count not verified" in text
    assert 'name="confirm_unverified"' in text and 'hx-include="#release-fields"' in text


def test_a_release_without_the_confirmation_is_refused(engine):
    unverified_review(engine)
    client = web(engine, "manual")
    response = post_form(client, "/ui/_/runs/run_8e90/release")
    assert response.status_code == 409
    assert "Confirm that you checked them" in response.text
    with db.reading(engine) as session:
        assert repo.get_run(session, "run_8e90").egress_state == "awaiting_review"


def test_a_confirmed_release_from_the_page(engine):
    unverified_review(engine)
    client = web(engine, "manual")
    post_form(client, "/ui/_/runs/run_8e90/release", confirm_unverified="on")
    with db.reading(engine) as session:
        assert repo.get_run(session, "run_8e90").egress_state == "released"
        decision = repo.decisions_about(session, SubjectType.EGRESS, "run_8e90")[0]
    assert decision.reason == "released with rules not verified: min_count"


def test_a_fully_checked_run_asks_for_no_confirmation(engine):
    to_review(engine)
    assert "confirm_unverified" not in web(engine, "manual").get("/ui/runs/run_8e90").text


def test_a_file_that_could_not_be_read_shows_why(engine):
    unread = {"file": "pipe.tsv", "size": None, "sha256": None, "verdict": "held_back",
              "reason": "could not be read as a regular file: not a regular file"}
    with db.writing(engine) as session:
        repo.save_run(session, "run_8e90", state="COMPLETE",
                      egress_files=list(mock.OUTPUT_FILES) + [unread])
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "pipe.tsv" in text and "unknown" in text
    assert "held back · could not be read as a regular file" in text


def test_a_run_listed_before_digests_were_recorded_still_shows(engine):
    older = [{key: value for key, value in row.items() if key != "sha256"}
             for row in mock.OUTPUT_FILES]
    with db.writing(engine) as session:
        repo.save_run(session, "run_8e90", state="COMPLETE", egress_files=older)
    response = web(engine, "manual").get("/ui/runs/run_8e90")
    assert response.status_code == 200 and "assoc_summary.tsv" in response.text


def test_files_listed_without_a_digest_cannot_be_released_from_the_page(engine):
    older = [{**row, "sha256": None} for row in mock.OUTPUT_FILES]
    with db.writing(engine) as session:
        repo.save_run(session, "run_8e90", state="COMPLETE", egress_files=older)
        repo.set_egress_state(session, "run_8e90", EgressState.RULES_PENDING)
        repo.set_egress_state(session, "run_8e90", EgressState.AWAITING_REVIEW)
    response = post(web(engine, "manual"), "/ui/_/runs/run_8e90/release")
    assert response.status_code == 409
    assert "no recorded sha256" in response.text
    with db.reading(engine) as session:
        assert repo.get_run(session, "run_8e90").egress_state == "awaiting_review"


@pytest.mark.parametrize("state", ["EXECUTOR_ERROR", "SYSTEM_ERROR"])
def test_a_failed_run_says_nothing_leaves_and_until_when_it_is_kept(engine, state):
    with db.writing(engine) as session:
        repo.save_run(session, "run_8e90", state=state)
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "Nothing leaves, the run failed" in text and "Egress not started" not in text
    assert f"Nothing leaves this node: the run ended with {state}" in text
    assert "counted from the end of the run" in text
    with db.writing(engine) as session:
        repo.save_run(session, "run_8e90", state=state, ended_at=mock_time())
        repo.start_clock_of_failed_run(session, "run_8e90", retain_seconds=3600)
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "The workspace is kept until" in text and "then removed" in text


def mock_time():
    from tests.store_support import NOW
    return NOW


def test_a_failed_run_with_no_request_shows_egress_as_before(engine):
    with db.writing(engine) as session:
        repo.save_run(session, "run_plain", state="EXECUTOR_ERROR")
    text = web(engine, "manual").get("/ui/runs/run_plain").text
    assert "Egress not started" in text and "Nothing leaves, the run failed" not in text


def given_up(engine, reason, kind=MessageKind.RELEASED_RESULT, state=EgressState.UNDELIVERED):
    with db.writing(engine) as session:
        run = repo.get_run(session, "run_8e90")
        run.egress_state = EgressState.RELEASED.value if kind == MessageKind.RELEASED_RESULT \
            else EgressState.WITHHELD.value
        message = repo.add_message(session, "run_8e90", kind, b"{}", NOW)
        repo.abandon_message(session, message.id, reason, NOW)
        if kind == MessageKind.RELEASED_RESULT:
            repo.set_egress_state(session, "run_8e90", state, NOW, retain_seconds=60)


def test_a_result_given_up_says_why_and_that_nothing_more_is_tried(engine):
    to_review(engine)
    with db.writing(engine) as session:
        repo.set_egress_state(session, "run_8e90", EgressState.RELEASED)
    given_up(engine, "task_lease_not_valid")
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "Not delivered" in text
    assert "the coordinator let go of the task&#39;s lease" in text
    assert "Nothing more is tried" in text


def test_a_notice_given_up_says_so(engine):
    to_review(engine)
    with db.writing(engine) as session:
        repo.set_egress_state(session, "run_8e90", EgressState.WITHHELD, retain_seconds=60)
    given_up(engine, "result_409", kind=MessageKind.WITHHELD_RESULT)
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "Notice not delivered: the coordinator holds other bytes for this result" in text


def test_the_page_shows_why_the_notice_says_a_result_was_withheld(engine):
    with db.writing(engine) as session:
        repo.get_run(session, "run_8e90").egress_state = EgressState.WITHHELD.value
        repo.add_message(session, "run_8e90", MessageKind.WITHHELD_RESULT,
                         b'{"statement":{"predicate":{"withheld_because":"manager"}}}', NOW)
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "giving the reason manager" in text


# A member a newer version took out (#174)


def paulos_run(engine):
    """A run of Paulo Neves under SEPSIS v1, waiting for review, and a v2 by the
    same proposer with the same key that leaves Paulo out."""
    from datetime import timedelta
    with db.writing(engine) as session:
        v1 = repo.study_version_named(session, mock.SEPSIS, 1)
        repo.add_request(session, request_id="req_pn", study_id=mock.SEPSIS,
                         study_version=1, study_digest=v1.digest,
                         workflow_digest="sha256:w", member="m-05", node=mock.NODE,
                         datasets=[], not_after=NOW + timedelta(days=1),
                         payload_digest="sha256:pn", raw=b"{}", now=NOW)
        repo.set_verdict(session, "req_pn", Verdict.ACCEPTED, run_id="run_pn")
        repo.save_run(session, "run_pn", state="COMPLETE", request_id="req_pn")
        proposer = next(row for row in repo.member_keys(session, v1.id)
                        if row.member == v1.proposer)
        v2 = repo.add_study_version(
            session, study_id=mock.SEPSIS, version=2, digest="sha256:sepsis-2",
            raw=b'{"v":2}', goal=v1.goal, proposer=v1.proposer,
            members=[{"member": v1.proposer}], nodes=[], datasets=list(v1.datasets),
            output_rules=v1.output_rules, now=NOW)
        repo.add_member_key(session, study_version_id=v2.id, member=v1.proposer,
                            ls_aai_id=proposer.ls_aai_id, signing_key=proposer.signing_key,
                            result_key=proposer.result_key, binding_token="t")
    to_review(engine, "run_pn")


def test_a_result_withheld_from_a_member_taken_out_says_why(engine):
    paulos_run(engine)
    with db.writing(engine) as session:
        repo.set_egress_state(session, "run_pn", EgressState.RELEASED)
        egress.seal_released(session, KEYS, lambda run_id: object(), node=mock.NODE,
                             keep_seconds=60)
    text = web(engine, "manual").get("/ui/runs/run_pn").text
    assert "Withheld: the member's keys are no longer in the study." in text


def test_a_release_for_a_member_taken_out_warns_first(engine):
    paulos_run(engine)
    text = web(engine, "manual").get("/ui/runs/run_pn").text
    warning = "The requester's keys are no longer in the study."
    assert warning in text and "A release sends a notice with no files." in text
    assert text.index(warning) < text.index("Release ")


def test_a_release_for_a_member_who_stays_has_no_warning(engine):
    paulos_run(engine)
    to_review(engine, "run_8e90")
    text = web(engine, "manual").get("/ui/runs/run_8e90").text
    assert "The requester's keys are no longer in the study." not in text
    assert "Release " in text


def test_the_audit_trail_is_read_only_for_the_egress_of_a_withheld_run(engine, monkeypatch):
    from ui.routes import runs as routes
    paulos_run(engine)
    calls = []
    real = routes.audit.read

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(routes.audit, "read", counting)
    client = web(engine, "manual")
    client.get("/ui/_/runs/run_pn/log")
    client.get("/ui/_/runs/run_pn/tab/egress")
    assert calls == []
    with db.writing(engine) as session:
        repo.set_egress_state(session, "run_pn", EgressState.RELEASED)
        egress.seal_released(session, KEYS, lambda run_id: object(), node=mock.NODE,
                             keep_seconds=60)
    client.get("/ui/_/runs/run_pn/tab/egress")
    assert calls == [1]

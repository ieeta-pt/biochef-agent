"""What each screen shows, read from the store and shaped for the templates.

Every statement on a page comes from a row here, or the page says it does not
know. Nothing is carried over from the mocks.
"""

import hashlib
import json
import os
from datetime import datetime, timedelta
from types import SimpleNamespace

from node import egress, membership, review
from node.keys import short_fingerprint
from store import repo
from store.errors import NotFound
from store.models import Decision
from store.states import (FAILED_RUN_STATES, TES_LEASE_SECONDS, TES_STATES, Action,
                          MessageKind, ResultRecipients, SubjectType, Verdict,
                          VersionState)
from ui import compare, format as fmt
import workspace_records

UNKNOWN_MEMBER = "unknown member"

PAGE_SIZE = 20

STATE_LABELS = {"pending": "Waiting in Inbox", "approved": "Approved",
                "refused": "Refused", "withdrawn": "Withdrawn",
                "superseded": "Superseded"}
RECIPIENT_LABELS = {ResultRecipients.SUBMITTER.value: "Submitter only"}
STATE_PILLS = {"pending": "warn", "approved": "ok", "refused": "bad",
               "withdrawn": "mute", "superseded": "mute"}
CHECK_LABELS = {
    "bad_signature": "bad signature", "key_not_listed": "key not listed",
    "wrong_node": "wrong node",
    "study_not_approved": "study not approved",
    "workflow_not_approved": "workflow not approved",
    "dataset_not_in_study": "dataset not in study", "expired": "expired",
    "replay": "replay", "cannot_decrypt": "cannot decrypt",
    "hash_mismatch": "hash mismatch", "token_invalid": "token invalid",
    "visa_missing": "visa missing", "access_revoked": "access revoked",
    "dataset_not_bound": "dataset not bound",
}


def version_title(session, version):
    return f"{repo.study_heading(session, version)} · v{version.version}"


def workflow_title(workflow):
    if workflow.name and workflow.version:
        return f"{workflow.name} · {workflow.version}"
    return fmt.short_digest(workflow.digest)


def _entry_label(entry):
    identifier = entry.get("ls_aai_id")
    if not identifier:
        return UNKNOWN_MEMBER
    return repo.member_label(SimpleNamespace(display_name=None, ls_aai_id=identifier))


def _labels(session, version):
    """How the page names each member id of a version."""
    keys = {row.member: row for row in repo.member_keys(session, version.id)}
    labels = {member: repo.member_label(row) for member, row in keys.items()}
    for entry in version.members:
        labels.setdefault(entry["member"], _entry_label(entry))
    return labels, keys


def _key_text(row):
    canonical = json.dumps(row.signing_key, sort_keys=True).encode()
    print_ = hashlib.sha256(canonical).hexdigest()
    return (f"signing es256:{print_[:4]}…{print_[-4:]} · "
            f"result {row.result_key[:12]}…")


# The sidebar


def sidebar(session, now):
    waiting = (len(repo.pending_study_versions(session))
               + len(repo.pending_workflow_versions(session)))
    refused = repo.count_refused_since(session, now - timedelta(hours=24))
    status = repo.node_status(session)
    polled = None
    if status is not None and status.last_poll_at is not None:
        polled = fmt.ago(status.last_poll_at, now)
    return {"counts": {"Inbox": str(waiting) if waiting else None,
                       "Requests": f"{refused} refused" if refused else None},
            "polled": polled}


# Inbox


def _node_names(version):
    return [entry.get("node", "") for entry in version.nodes]


def _what_changed(replaced, version):
    """What a pending version changes from the approved one, as short sentences.

    The end comes first: until when the data is used is what the data manager answers for.
    What the keys and the rules are is on the version's own page.
    """
    said = []
    ends, ends_before = _ends(version, replaced)
    if ends_before is not None:
        said.append(f"Ends {ends} instead of {ends_before}.")
    if version.goal != replaced.goal:
        said.append("What it is for changed.")
    changes = []
    for noun, where, before, now in (
            ("member", "", [entry["member"] for entry in replaced.members],
             [entry["member"] for entry in version.members]),
            ("dataset", " here", replaced.datasets, version.datasets),
            ("node", "", _node_names(replaced), _node_names(version))):
        for names, what in zip(compare.listed_changes(before, now), ("added", "removed")):
            if names:
                changes.append(f"{compare.plural(len(names), noun)} {what}{where}")
    rules = compare.count_rule_changes(replaced.output_rules, version.output_rules)
    if rules:
        changes.append(f'{compare.plural(rules, "output rule")} changed')
    if changes:
        said.append(f'{", ".join(changes)}.')
    return said


def _ends(version, approved):
    """When a version ends, and when the approved one does if that is another moment."""
    if approved is None or version.ends_at == approved.ends_at:
        return _date(version.ends_at), None
    if version.ends_at is None or approved.ends_at is None:
        return _date(version.ends_at), _date(approved.ends_at)
    return fmt.apart(version.ends_at, approved.ends_at)


def _date(moment):
    return fmt.date(moment) if moment is not None else "no date"


def _study_item(session, version, selected):
    replaced = repo.approved_version(session, version.study_id)
    keys = repo.member_keys(session, version.id)
    listed = {entry["member"] for entry in version.members}
    # As rule 6.2.3: every member who runs jobs is verified; result-only members need no keys.
    runners = {entry["member"] for entry in version.members if entry.get("runs_jobs", True)}
    verified = {row.member for row in keys if row.identity_verified}
    failed = not listed or bool(runners - verified)
    if replaced is None:
        summary = (f'New study. {compare.plural(len(listed), "member")}, '
                   f'{compare.plural(len(version.nodes), "node")}.')
        if version.ends_at is not None:
            summary += f" Ends {fmt.date(version.ends_at)}."
        pill = ("info", "New")
    else:
        summary = " ".join([f"Replaces approved v{replaced.version}.",
                            *_what_changed(replaced, version)])
        pill = ("warn", "Re-approval needed")
    if failed:
        pill = ("bad", "Check failed · cannot be approved")
    return {"kind": "Study version", "at": version.received_at,
            "when": fmt.minute(version.received_at),
            "title": version_title(session, version), "summary": summary,
            "pill": pill, "study_id": version.id, "workflow_id": None,
            "selected": version.id == selected,
            "href": f"/ui/inbox/study/{version.id}"}


def _approved_before(session, workflow):
    """Where this node approved the same workflow in an earlier version of the study, or None.

    A new study version asks for every workflow again, and one with the same hash has the
    same tools and parameter values, so the data manager is told they read it before.
    """
    found = repo.approved_in_an_earlier_version(session, workflow)
    if found is None:
        return None
    version, decision = found
    return f"v{version.version} on {fmt.day(decision.at)}"


def _workflow_item(session, workflow):
    study_version = repo.get_study_version(session, workflow.study_version_id)
    summary = f"Under {version_title(session, study_version)}."
    before = _approved_before(session, workflow)
    if before is not None:
        summary += f" The same workflow this node approved under {before}."
    base = baseline(session, workflow)
    if base is not None:
        tags = compare.step_tags(base.steps, workflow.steps)
        changed = sum(tag == "tool changed" for tag in tags.values())
        if changed:
            summary += f' {compare.plural(changed, "tool")} changed.'
    return {"kind": "Workflow version", "at": workflow.received_at,
            "when": fmt.minute(workflow.received_at),
            "title": workflow_title(workflow), "summary": summary,
            "pill": ("info", "New workflow version"), "study_id": None,
            "workflow_id": workflow.id, "selected": False,
            "href": f"/ui/workflows/{workflow.id}"}


def inbox_items(session, selected=None):
    """Everything waiting, newest first."""
    items = [_study_item(session, row, selected)
             for row in repo.pending_study_versions(session)]
    items += [_workflow_item(session, row)
              for row in repo.pending_workflow_versions(session)]
    return sorted(items, key=lambda item: item["at"], reverse=True)


def first_study(items):
    return next((item["study_id"] for item in items if item["study_id"]), None)


def _members(session, version, approved):
    labels, keys = _labels(session, version)
    before = {entry["member"] for entry in approved.members} if approved else None
    rows = []
    for entry in version.members:
        member = entry["member"]
        key = keys.get(member)
        runs = entry.get("runs_jobs", True)
        accepted = repo.acceptance_of(session, version.id, member)
        error = key.identity_error if key else "No keys were received."
        rows.append({
            "member": member,
            "label": labels[member], "proposer": member == version.proposer,
            "new": before is not None and member not in before,
            "new_keys": False, "stopped_running": False,
            "runs_jobs": runs,
            "verified": not runs or bool(key and key.identity_verified),
            "error": error,
            "key_text": _key_text(key) if key else None,
            "rems": _rems_label(accepted) if runs else None})
    removed = []
    if approved is not None:
        old_labels, _ = _labels(session, approved)
        now_listed = {entry["member"] for entry in version.members}
        removed = [old_labels[entry["member"]] for entry in approved.members
                   if entry["member"] not in now_listed]
    return rows, removed


def _nodes(session, version, settings, approved=None):
    names = _node_names(version)
    latest = repo.latest_federation_list(session)
    if latest is None:
        check = ("warn", "No signed site list yet")
    else:
        known = {entry.get("node") for entry in latest.nodes}
        missing = [name for name in names if name not in known]
        if missing:
            check = ("bad", f'Not on the signed site list v{latest.version}: '
                            f'{", ".join(missing)}')
        else:
            check = ("ok", f"all on the signed site list v{latest.version}")
    shown = [f"{name} (this node)" if name == settings.node_name else name
             for name in names]
    added, removed = (compare.listed_changes(_node_names(approved), names)
                      if approved is not None else ([], []))
    return {"names": ", ".join(shown), "check": check,
            "added": ", ".join(added), "removed": ", ".join(removed)}


def _datasets(session, version, approved=None):
    return [{"id": dataset,
             "bound": repo.dataset_binding(session, dataset) is not None,
             "new": approved is not None and dataset not in approved.datasets}
            for dataset in version.datasets]


def rules_verdict(version, policy):
    if policy is None:
        return None
    verdict = policy.check_rules(version.output_rules)
    return {"name": policy.name, "acceptable": verdict.acceptable,
            "text": verdict.text}


REMS_LABELS = {
    # Left as a draft when it has licenses this node may not accept for the member.
    "application.state/draft": "REMS draft: the member accepts its licenses there and submits it",
    "application.state/submitted": "waiting for the DAC in REMS",
    "application.state/approved": "approved by the DAC in REMS",
    "application.state/rejected": "rejected by the DAC in REMS",
    "application.state/closed": "REMS application closed",
    "application.state/revoked": "access revoked in REMS",
}


def _rems_label(accepted):
    if accepted is None:
        return "has not accepted this version"
    if accepted.rems_state is None:
        return "REMS application not filed yet"
    return REMS_LABELS.get(accepted.rems_state, accepted.rems_state)


def _approval_blockers(session, version, approved_row, failed, settings=None):
    blockers = [f"{row['label']}: identity not verified" for row in failed]
    if settings is not None and settings.rems and not repo.rems_approved(session, version):
        accepted = repo.acceptance_of(session, version.id, version.proposer)
        blockers.append(f"The DAC has not approved the proposer's application: "
                        f"{_rems_label(accepted)}.")
    if not version.members:
        blockers.append("This version lists no members.")
    if approved_row is not None and approved_row.version > version.version:
        blockers.append(f"v{approved_row.version} is already approved, and an "
                        f"older version cannot replace it.")
    return blockers


KEYS_STOPPED = ("The keys this version takes out stopped signing when it arrived, and "
                "no result is sealed to them. Refusing this version does not bring "
                "them back.")
KEYS_WAIT = ("This version is signed with a key this node has not approved for the "
             "proposer. It takes no keys out until it is approved.")


def _keys_note(session, version, approved):
    """What the keys a pending version takes out mean, as node/membership.py decides."""
    if not membership.counts(session, version, approved):
        return KEYS_WAIT
    deciding = membership.deciding_version(session, version.study_id)
    if deciding.id == version.id:
        return KEYS_STOPPED
    return (f"A newer version, v{deciding.version}, now decides which keys may sign. "
            f"This version takes none out by itself.")


def _keys_taken_out(session, version, approved):
    """{member: their keys in the approved version} for those `version` drops, whether
    it removes the member, replaces a key, or moves them to results only."""
    return {row.member: row for row in repo.member_keys(session, approved.id)
            if not membership.lists(session, version, row.member, row.signing_key,
                                    row.result_key)}


def _proposer_note(session, version, approved):
    """What changed about who proposes, against the approved version, or None."""
    now = next((row for row in repo.member_keys(session, version.id)
                if row.member == version.proposer), None)
    then = next((row for row in repo.member_keys(session, approved.id)
                 if row.member == approved.proposer), None)
    # The identity first, and the key only after it.
    if version.proposer != approved.proposer or now is None or then is None:
        labels, _ = _labels(session, version)
        old_labels, _ = _labels(session, approved)
        return ("bad", f"Another person proposes this version: "
                       f"{labels.get(version.proposer, UNKNOWN_MEMBER)}. "
                       f"v{approved.version} was proposed by "
                       f"{old_labels.get(approved.proposer, UNKNOWN_MEMBER)}.")
    if now.ls_aai_id != then.ls_aai_id:
        return ("bad", f"The proposer of this version has another LS Login identity "
                       f"than the proposer of v{approved.version}.")
    if not membership.same_signing_key(now.signing_key, then.signing_key):
        if not now.identity_verified:
            # The identity is only what the document says until the token is checked.
            return ("bad" if now.identity_error else "warn",
                    f"The proposer signs with new keys, and their identity is not "
                    f"verified. This node cannot say whether it is the proposer of "
                    f"v{approved.version}.")
        return ("warn", f"The proposer signs with new keys. Same LS Login identity "
                        f"as the proposer of v{approved.version}.")
    return None


def study_detail(session, version, settings, policy):
    approved = None
    pending = version.state == VersionState.PENDING.value
    current = repo.approved_version(session, version.study_id)
    if pending and current is not None and current.id != version.id:
        approved = current
    members, removed = _members(session, version, approved)
    failed = [row for row in members if not row["verified"]]
    labels, _ = _labels(session, version)
    keys_note = proposer_note = None
    if approved is not None:
        taken_out = _keys_taken_out(session, version, approved)
        for row in members:
            before = taken_out.get(row["member"])
            row["new_keys"] = before is not None and row["runs_jobs"]
            row["stopped_running"] = before is not None and not row["runs_jobs"]
            if row["stopped_running"]:
                # This version names them by id alone; the approved one knew who they are.
                row["label"] = repo.member_label(before)
        if taken_out:
            keys_note = _keys_note(session, version, approved)
        proposer_note = _proposer_note(session, version, approved)

    compared = None
    if approved is not None:
        decision = _last_action(session, approved, Action.APPROVE)
        when = fmt.day(decision.at) if decision else "date not recorded"
        compared = {"version": approved.version, "when": when,
                    "href": f"/ui/studies/{approved.study_id}"}

    if approved is not None:
        lines = compare.rule_diff(approved.output_rules, version.output_rules)
        rules_changed = compare.count_rule_changes(approved.output_rules,
                                                   version.output_rules) > 0
    else:
        lines = [("same", line)
                 for line in compare.rule_lines(version.output_rules).values()]
        rules_changed = False

    ends, ends_before = _ends(version, approved)
    supersedes = (f"Approving v{version.version} supersedes v{approved.version}. "
                  if approved else "")
    return {
        "id": version.id, "version": version.version, "pending": pending,
        "study_id": version.study_id,
        "state": version.state, "state_label": STATE_LABELS[version.state],
        "state_pill": STATE_PILLS[version.state],
        "title": version_title(session, version), "compared": compared,
        "proposer": labels.get(version.proposer, UNKNOWN_MEMBER),
        "members": members, "removed": removed, "failed": failed,
        "keys_note": keys_note, "proposer_note": proposer_note,
        "goal": version.goal,
        "goal_before": (approved.goal if approved is not None
                        and approved.goal != version.goal else None),
        "ends": ends, "ends_before": ends_before,
        "datasets": _datasets(session, version, approved),
        "datasets_removed": ([dataset for dataset in approved.datasets
                              if dataset not in version.datasets] if approved else []),
        "nodes": _nodes(session, version, settings, approved),
        "recipients": RECIPIENT_LABELS[version.result_recipients],
        "recipients_note": f"Unchanged from v{approved.version}" if approved else None,
        "rule_lines": lines, "rules_changed": rules_changed,
        "verdict": rules_verdict(version, policy) if pending else None,
        "blockers": _approval_blockers(session, version, current, failed, settings),
        "rems": settings.rems,
        "approve_note": f"{supersedes}Only one version of a study is valid at a time.",
        "status": status_of(session, SubjectType.STUDY_VERSION, version),
    }


def _last_action(session, row, action, subject=SubjectType.STUDY_VERSION):
    for decision in repo.decisions_about(session, subject, row.id):
        if decision.action == action.value:
            return decision
    return None


# After a decision


def _study_message(session, version, decision):
    label = f"v{version.version}"
    action = Action(decision.action)
    if action is Action.APPROVE:
        replaced = repo.versions_replaced_at(session, version)
        if replaced is None:
            return "ok", f"{label} approved and signed."
        return "ok", (f"{label} approved and signed. v{replaced.version} was "
                      f"superseded at the same time; its runs and logs stay in the "
                      f"study history.")
    if action is Action.REFUSE:
        current = repo.approved_version(session, version.study_id)
        message = f"{label} refused and signed"
        message += ", with your comment." if decision.comment else "."
        if current is not None:
            message += f" v{current.version} stays approved."
        return "bad", message
    return "bad", f"{label} withdrawn and signed."


def _workflow_message(session, workflow, decision):
    action = Action(decision.action)
    if action is Action.APPROVE:
        study_version = repo.get_study_version(session, workflow.study_version_id)
        return "ok", (f"Approved and signed. {workflow_title(workflow)} is now "
                      f"listed under {version_title(session, study_version)}.")
    word = "Refused" if action is Action.REFUSE else "Withdrawn"
    return "bad", f"{word} and signed."


def status_of(session, subject_type, row):
    """The line shown while a decision has not left this node, or None."""
    about = repo.decisions_about(session, subject_type, row.id)
    if not about or repo.has_left(about[0]):
        return None
    decision = about[0]
    if decision.reason == review.SUPERSEDED:
        return None
    if subject_type is SubjectType.STUDY_VERSION:
        kind, message = _study_message(session, row, decision)
    else:
        kind, message = _workflow_message(session, row, decision)
    return {"kind": kind, "message": message, "decision_id": decision.id,
            "can_undo": review.undo_refusal(session, decision) is None}


# Studies


def _main_version(versions):
    """The version a study is shown by: the approved one, else the latest decided."""
    for row in versions:
        if row.state == VersionState.APPROVED.value:
            return row
    for row in versions:
        if row.state != VersionState.PENDING.value:
            return row
    return None


def _study_card(session, study_id, selected):
    versions = repo.study_versions(session, study_id)
    main = _main_version(versions)
    if main is None or main.state == VersionState.REFUSED.value:
        return None
    listed = repo.workflow_versions(session, main.id)
    workflows = [row for row in listed if row.state == VersionState.APPROVED.value]
    unreviewed = [row for row in listed if row.state == VersionState.PENDING.value]
    requests = repo.count_requests_of_study(session, study_id)
    waiting = next((row for row in versions
                    if row.state == VersionState.PENDING.value), None)
    if main.state == VersionState.APPROVED.value:
        # The Workflows tab counts every version of the study, so a version still
        # waiting for review is said here too, or the two numbers would disagree.
        parts = [f'{compare.plural(len(workflows), "workflow")} approved']
        if unreviewed:
            parts.append(f"{len(unreviewed)} waiting")
        parts.append(compare.plural(requests, "request"))
        note = " · ".join(parts)
    else:
        note = (f"{STATE_LABELS[main.state]} {fmt.day(main.state_changed_at)}, "
                f"kept for the audit log")
    return {"study_id": study_id, "title": version_title(session, main),
            "state": STATE_LABELS[main.state], "pill": STATE_PILLS[main.state],
            "approved": main.state == VersionState.APPROVED.value, "note": note,
            "waiting": waiting and {"version": waiting.version,
                                    "href": f"/ui/inbox/study/{waiting.id}"},
            "selected": study_id == selected, "href": f"/ui/studies/{study_id}"}


def study_cards(session, selected=None):
    cards = [_study_card(session, study_id, selected)
             for study_id in repo.studies_with_versions(session)]
    cards = [card for card in cards if card is not None]
    return sorted(cards, key=lambda card: not card["approved"])


def first_card(cards):
    return cards[0]["study_id"] if cards else None


def _version_row(session, version, versions):
    href = None
    if version.state == VersionState.PENDING.value:
        href = f"/ui/inbox/study/{version.id}"
    about = repo.decisions_about(session, SubjectType.STUDY_VERSION, version.id)
    decision = about[0] if about else None
    by = "n/a"
    if decision is not None:
        by = decision.user
        if decision.reason == review.SUPERSEDED:
            newer = next(
                (row for row in reversed(versions)
                 if row.version > version.version and row.state_changed_at
                 == version.state_changed_at), None)
            by = (f"automatic, when v{newer.version} was approved by {decision.user}"
                  if newer else f"automatic, by {decision.user}")
    return {"version": version.version, "href": href,
            "state": STATE_LABELS[version.state], "pill": STATE_PILLS[version.state],
            "decided": fmt.minute(decision.at) if decision else "n/a", "by": by}


def study_page(session, study_id, settings, tab):
    versions = repo.study_versions(session, study_id)
    if not versions:
        return None
    main = _main_version(versions) or versions[0]
    labels, keys = _labels(session, main)
    approval = _last_action(session, main, Action.APPROVE)
    subtitle = STATE_LABELS[main.state]
    if main.state == VersionState.APPROVED.value and approval is not None:
        subtitle = f"Approved {fmt.day(approval.at)} by {approval.user}"
    elif main.state != VersionState.PENDING.value:
        subtitle = f"{subtitle} {fmt.day(main.state_changed_at)}"
    listed = [entry["member"] for entry in main.members]
    verified = all(keys.get(member) is not None and keys[member].identity_verified
                   for member in listed)
    # Who a newer version that counts no longer lists, as check 1 sees it.
    stopped = {}
    if main.state == VersionState.APPROVED.value:
        deciding = membership.deciding_version(session, study_id)
        if deciding is not None and deciding.id != main.id:
            stopped = {member: {"version": deciding.version,
                                "href": f"/ui/inbox/study/{deciding.id}"}
                       for member, key in keys.items()
                       if not membership.lists(session, deciding, member,
                                               key.signing_key, key.result_key)}
    return {
        "study_id": study_id, "version_id": main.id,
        "title": version_title(session, main), "subtitle": subtitle,
        "can_withdraw": main.state == VersionState.APPROVED.value,
        "tab": tab,
        "workflow_count": len(repo.workflow_versions(session, main.id)),
        "request_count": repo.count_requests_of_study(session, study_id),
        "status": status_of(session, SubjectType.STUDY_VERSION, main),
        "members": [{"label": labels[member],
                     "proposer": member == main.proposer,
                     "stopped": stopped.get(member)} for member in listed],
        "verified": verified, "datasets": _datasets(session, main),
        "recipients": RECIPIENT_LABELS[main.result_recipients],
        "required_visa": settings.required_visa,
        "rule_lines": list(compare.rule_lines(main.output_rules).values()),
        "versions": [_version_row(session, row, versions) for row in versions],
    }


def _param_summary(steps):
    pairs = []
    for step in steps:
        for name, value in (step.get("paramValues") or {}).items():
            pairs.append(f"{name} {value}")
    return " · ".join(pairs)


def workflow_rows(session, version_id):
    version = repo.get_study_version(session, version_id)
    rows = []
    for workflow in repo.workflow_versions(session, version_id):
        count = repo.count_requests_of_workflow(
            session, workflow.study_id, version.version, workflow.digest)
        pending = workflow.state == VersionState.PENDING.value
        rows.append({
            "id": workflow.id, "title": workflow_title(workflow),
            "params": _param_summary(workflow.steps),
            "digest": fmt.short_digest(workflow.digest).partition(":")[2],
            "state": "New version" if pending else STATE_LABELS[workflow.state],
            "pill": "info" if pending else STATE_PILLS[workflow.state],
            "requests": "n/a" if pending else str(count), "pending": pending,
            "can_withdraw": workflow.state == VersionState.APPROVED.value,
            "status": status_of(session, SubjectType.WORKFLOW_VERSION, workflow)})
    return rows


def _check_pill(request):
    if request.verdict == Verdict.REFUSED.value:
        label = CHECK_LABELS.get(request.failed_check, request.failed_check)
        return "bad", f"Refused · {label}"
    if request.verdict == Verdict.ACCEPTED.value:
        return "ok", "Accepted"
    return "mute", "Not checked yet"


def _run_text(session, request):
    if request.verdict != Verdict.ACCEPTED.value or request.run_id is None:
        return "n/a"
    run = repo.get_run(session, request.run_id)
    if run.state != "COMPLETE":
        return run.state.capitalize()
    if run.egress_state == "sent":
        return "Done · sent"
    if run.egress_state == "undelivered":
        return "Done · not delivered"
    if run.egress_state in ("released", "withheld"):
        return f"Done · {run.egress_state}"
    return "Done · in review"


def request_rows(session, study_id, offset=0):
    """A page of a study's requests, and how many remain after it."""
    versions = repo.study_versions(session, study_id)
    titles, labels = {}, {}
    for version in versions:
        version_labels, _ = _labels(session, version)
        labels[version.version] = version_labels
        for workflow in repo.workflow_versions(session, version.id):
            titles[workflow.digest] = workflow_title(workflow)
    rows = []
    for request in repo.requests_of_study(session, study_id, limit=PAGE_SIZE,
                                          offset=offset):
        rows.append({
            "request_id": request.request_id,
            "member": labels.get(request.study_version, {}).get(
                request.member, UNKNOWN_MEMBER),
            "workflow": titles.get(request.workflow_digest,
                                   fmt.short_digest(request.workflow_digest)),
            "check": _check_pill(request), "run": _run_text(session, request),
            "run_id": (request.run_id if request.verdict == Verdict.ACCEPTED.value
                       else None)})
    total = repo.count_requests_of_study(session, study_id)
    shown = offset + len(rows)
    return {"rows": rows, "older": max(0, total - shown), "next_offset": shown,
            "study_id": study_id}


# Requests

REQUEST_CHECKS = (
    ("bad_signature", "Request signed by a member the study still lists"),
    ("wrong_node", "Addressed to this node"),
    ("study_not_approved", "Study version approved here"),
    ("workflow_not_approved", "Workflow hash approved for this study"),
    ("dataset_not_in_study", "Datasets named by the study"),
    ("expired", "Not expired"),
    ("replay", "Not seen before"),
    ("cannot_decrypt", "Payload decrypts with this node key"),
    ("hash_mismatch", "Workflow hash recomputed from tools and values"),
    ("visa_missing", "Member visas allow the datasets"),
    ("dataset_not_bound", "Datasets bound to local data"),
)


def _check_marks(request):
    """Each check as passed, failed or not reached, from what the request recorded."""
    if request.verdict is None:
        return [("waiting", text) for _, text in REQUEST_CHECKS]
    stop = None
    if request.verdict == Verdict.REFUSED.value:
        stop = request.failed_check
        # The other ways checks 1 and 10 refuse mark the same lines.
        if stop == "key_not_listed":
            stop = "bad_signature"
        elif stop in ("token_invalid", "access_revoked"):
            stop = "visa_missing"
    marks, reached = [], True
    for code, text in REQUEST_CHECKS:
        if not reached:
            marks.append(("not_reached", text))
        elif code == stop:
            marks.append(("failed", text))
            reached = False
        else:
            marks.append(("passed", text))
    return marks


def _request_pill(session, request):
    if request.verdict == Verdict.ACCEPTED.value and request.run_id:
        run = repo.get_run(session, request.run_id)
        if run.egress_state == "sent":
            return "ok", "Accepted · result sent"
        if run.egress_state == "undelivered":
            return "bad", "Accepted · result not delivered"
        return "ok", f"Accepted · run {run.state}"
    return _check_pill(request)


def _titles_of_study(session, request):
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    if version is None:
        return f"{request.study_id} · v{request.study_version}", {}, {}
    titles = {row.digest: workflow_title(row)
              for row in repo.workflow_versions(session, version.id)}
    labels, _ = _labels(session, version)
    return version_title(session, version), titles, labels


def _request_row(session, request):
    study, titles, labels = _titles_of_study(session, request)
    pill = _request_pill(session, request)
    return {"id": request.request_id, "study": study,
            "workflow": titles.get(request.workflow_digest,
                                   fmt.short_digest(request.workflow_digest)),
            "member": labels.get(request.member, UNKNOWN_MEMBER),
            "when": fmt.minute(request.received_at), "pill": pill}


def _repeats(request):
    """What the deliveries after the first got. None when there were none."""
    if not request.repeats:
        return None
    times = "once" if request.repeats == 1 else f"{request.repeats} times"
    got = ("joined this run" if request.verdict == Verdict.ACCEPTED.value
           else "got the same refusal")
    return (f"Delivered again {times}, last {fmt.minute(request.last_repeat_at)}. "
            f"The same request_id {got}.")


def _visa_reasons(session, request, required_visa):
    """Why a visa_missing refusal can never pass as things are: a value nobody set.

    This is the binding as it is now, which is what a new request would meet.
    """
    if request.failed_check != "visa_missing" or not required_visa:
        return []
    reasons = []
    for dataset in request.datasets:
        row = repo.dataset_binding(session, dataset)
        if row is not None and not row.visa_value:
            reasons.append(f"{dataset} has no visa value on this node, so no "
                           f"{required_visa} visa can match it. Set it on the "
                           f"Datasets page.")
    return reasons


def _request_panel(session, request, required_visa=None):
    has_run = request.verdict == Verdict.ACCEPTED.value and request.run_id is not None
    return {"id": request.request_id, "expires": fmt.minute(request.not_after),
            "marks": _check_marks(request), "run_id": request.run_id if has_run else None,
            "refused": request.verdict == Verdict.REFUSED.value,
            "repeats": _repeats(request),
            "reasons": _visa_reasons(session, request, required_visa)}


FILTERS = {"all": None, "accepted": (Verdict.ACCEPTED,),
           "refused": (Verdict.REFUSED,)}


def requests_page(session, now, shown="all", selected=None, required_visa=None):
    since = now - timedelta(hours=24)
    everything = repo.requests_since(session, since)
    counts = {"all": len(everything),
              "accepted": len(repo.requests_since(session, since, FILTERS["accepted"])),
              "refused": len(repo.requests_since(session, since, FILTERS["refused"]))}
    rows = repo.requests_since(session, since, FILTERS[shown])
    chosen = next((row for row in rows if row.request_id == selected),
                  rows[0] if rows else None)
    return {"filter": shown, "selected": chosen.request_id if chosen else None,
            "tabs": [("all", f'All {counts["all"]}'),
                     ("accepted", f'Accepted {counts["accepted"]}'),
                     ("refused", f'Refused {counts["refused"]}')],
            "rows": [_request_row(session, row) for row in rows],
            "panel": (_request_panel(session, chosen, required_visa) if chosen
                      else None)}


# Run

STEP_PILLS = {"COMPLETE": "ok", "RUNNING": "info", "FAILED": "bad", "PENDING": "mute"}
RUN_PILLS = {"COMPLETE": "ok", "RUNNING": "info", "QUEUED": "mute",
             "INITIALIZING": "info", "CANCELING": "warn", "CANCELED": "mute",
             "EXECUTOR_ERROR": "bad", "SYSTEM_ERROR": "bad"}
EGRESS_LABELS = {
    "not_ready": ("mute", "Egress not started"),
    "rules_pending": ("mute", "Checking output rules"),
    "awaiting_airlock": ("warn", "Waiting for the airlock"),
    "awaiting_review": ("warn", "Waiting for your review"),
    "released": ("ok", "Released"), "withheld": ("bad", "Withheld"),
    "sent": ("ok", "Result sent"), "undelivered": ("bad", "Not delivered")}

GIVEN_UP = {
    "task_lease_not_valid": "the coordinator let go of the task's lease",
    "task_canceled": "the coordinator canceled the task",
    "task_decision_404": "the coordinator no longer knows the task",
    "task_decision_409": "the coordinator holds another verdict for the task",
    "task_event_404": "the coordinator no longer knows the task",
    "task_result_404": "the coordinator no longer knows the task",
    "result_404": "the coordinator no longer knows the task",
    "result_409": "the coordinator holds other bytes for this result",
    "result_422": "the coordinator refused the result as not valid",
}
"""Why a message was given up (node/egress.py), in words. Anything else is shown as it is."""


def _given_up(message):
    if message is None or message.abandoned_at is None:
        return None
    reason = message.abandoned_reason or ""
    return {"at": fmt.minute(message.abandoned_at), "why": GIVEN_UP.get(reason, reason)}
LIVE_STATES = ("QUEUED", "INITIALIZING", "RUNNING", "CANCELING")


def _size(bytes_):
    if bytes_ is None:
        return "unknown"
    if bytes_ >= 1_000_000:
        return f"{bytes_ / 1_000_000:.1f} MB"
    if bytes_ >= 1_000:
        return f"{bytes_ // 1_000} KB"
    return f"{bytes_} B"


def _duration(step):
    if not step.get("started_at") or not step.get("ended_at"):
        return None
    start = datetime.fromisoformat(step["started_at"])
    end = datetime.fromisoformat(step["ended_at"])
    return f"{max(1, round((end - start).total_seconds() / 60))} min"


def _egress_decision(session, run_id):
    about = repo.decisions_about(session, SubjectType.EGRESS, run_id)
    return about[0] if about else None


def run_page(session, run, tab, settings, log="run", events=()):
    request = (repo.get_request(session, run.request_id)
               if run.request_id else None)
    study = workflow = member = None
    if request is not None:
        study, titles, labels = _titles_of_study(session, request)
        workflow = titles.get(request.workflow_digest,
                              fmt.short_digest(request.workflow_digest))
        member = labels.get(request.member, UNKNOWN_MEMBER)
    files = run.egress_files
    # A request's run that ended with an error has nothing to send: it waits for
    # no egress, and its workspace follows the retention setting from its end.
    failed = (run.request_id is not None and run.state in FAILED_RUN_STATES
              and run.egress_state == "not_ready")
    held = sum(row.get("verdict") == "held_back" for row in files)
    good = sum(row.get("verdict") == "pass" for row in files)
    decision = _egress_decision(session, run.run_id)
    notice = repo.last_message_of(session, run.run_id, MessageKind.WITHHELD_RESULT)
    # A result whose attempt was let go waits for the next one, so the message
    # given up for that attempt is shown only once nothing more will be tried.
    result = repo.message_of(session, run.run_id, MessageKind.RELEASED_RESULT)
    if result is None and run.egress_state == "undelivered":
        result = repo.last_message_of(session, run.run_id, MessageKind.RELEASED_RESULT)
    can_undo = bool(decision and not repo.has_left(decision)
                    and run.egress_state in ("released", "withheld"))
    # Read from the audit trail, as the Node screen reads it.
    not_sealed = any(event.get("event") == egress.EVENT_NOT_SEALED
                     and event.get("run_id") == run.run_id for event in events)
    keys_gone = (request is not None and result is None
                 and not membership.keys_still_listed(session, request))
    return {
        "id": run.run_id, "tab": tab, "log": log,
        "request_id": run.request_id, "study": study, "workflow": workflow,
        "member": member,
        "started": fmt.minute(run.started_at) if run.started_at else None,
        "ended": fmt.minute(run.ended_at) if run.ended_at else None,
        "state": run.state, "state_pill": RUN_PILLS.get(run.state, "mute"),
        "egress": (("mute", "Nothing leaves, the run failed") if failed
                   else EGRESS_LABELS[run.egress_state]),
        "egress_state": run.egress_state, "failed": failed,
        "kept_until": fmt.minute(run.retain_until) if run.retain_until else None,
        "mode": settings.egress_mode,
        "steps": [{"id": row["id"], "state": row["state"],
                   "pill": STEP_PILLS.get(row["state"], "mute"),
                   "time": _duration(row)} for row in run.steps],
        "files": [{"file": row["file"], "size": _size(row["size"]),
                   "pass": row.get("verdict") == "pass",
                   "judged": row.get("verdict") is not None,
                   "reason": row.get("reason"),
                   "unverified": row.get("unverified", [])} for row in files],
        "good": good, "held": held,
        "unverified": egress.unverified(run),
        "airlock_at": fmt.minute(run.airlock_at) if run.airlock_at else None,
        "notice": notice and {"sent": fmt.minute(notice.sent_at) if notice.sent_at
                              else None, "given_up": _given_up(notice)},
        "given_up": _given_up(result), "sealed": result is not None,
        "not_sealed": not_sealed, "keys_gone": keys_gone,
        "review_open": (run.egress_state == "awaiting_review"
                        and settings.egress_mode == "manual"),
        "decision": decision and {
            "id": decision.id, "by": decision.user, "at": fmt.minute(decision.at),
            "action": decision.action, "can_undo": can_undo},
        "live": run.state in LIVE_STATES,
        "can_cancel": run.state in ("QUEUED", "INITIALIZING", "RUNNING")
        and not run.cancel_requested,
        "cancel_requested": run.cancel_requested,
        "log_tabs": ["run"] + [row["id"] for row in run.steps],
        "log_text": _log_text(run, log), "node_logs_ready": not run.state in LIVE_STATES,
        "has_manifest": run.manifest_path is not None,
        "exit_code": run.exit_code,
    }


def _log_text(run, log):
    if log == "run":
        return (run.log_stdout + run.log_stderr) or "Nothing logged yet."
    entry = run.node_logs.get(log)
    if entry is None:
        return "This step has no log. Per step logs exist only after the run ends."
    return (entry.get("stdout", "") + entry.get("stderr", "")) or "Nothing logged."


# Node

SIGNING_TEXT = {"strict": "strict · unsigned tools never run",
                "warn": "warn · unsigned tools run, with a warning",
                "off": "off · tool signatures are not checked"}
ACTIONS = {"approve": "approved", "refuse": "refused", "withdraw": "withdrawn",
           "release": "released", "withhold": "withheld", "bind": "bound",
           "unbind": "unbound", "cancel": "cancelled"}
SUBJECTS = {"study_version": "Study version", "workflow_version": "Workflow version",
            "request": "Request", "run": "Run", "egress": "Egress",
            "dataset_binding": "Dataset"}
AUDIT_ROWS = 50

EVENT_LABELS = {
    "node.egress.notice": "Notice of a withheld result signed",
    "node.egress.sent": "Result encrypted, signed and sent",
    "node.egress.not_sent": "Result withheld, the files no longer match the release",
    "node.egress.not_sealed": "Result withheld, the member's keys are no longer in the study",
    "node.egress.not_delivered": lambda event: (
        f'{"Result" if event.get("kind") == "released_result" else "Notice"} not delivered, '
        f'given up: {GIVEN_UP.get(event.get("reason") or "", event.get("reason") or "?")}'),
    "node.coordinator.task_lost": lambda event: (
        f'Task {event.get("task_id") or "?"} attempt {event.get("attempt") or "?"} let go '
        f'({event.get("reason") or "?"})'),
    "node.coordinator.decision_refused": lambda event: (
        f'Decision {event.get("decision_id") or "?"} refused by the coordinator '
        f'({event.get("status") or "?"}), not sent again'),
    "node.workspace.orphan_found": lambda event: (
        f"{_whose_directory(event)} left by a restart found, kept for now"),
    "node.workspace.orphan_removed": lambda event: (
        f"{_whose_directory(event)} left by a restart removed"),
    "node.workspace.orphan_kept": lambda event: (
        f"{_whose_directory(event)} left by a restart not removed"),
    "node.workspace.orphan_not_removed": lambda event: (
        f"{_whose_directory(event)} left by a restart still on disk"),
    "node.workspace.orphan_not_finished": lambda event: (
        f"What a lost {'task' if _from_tes(event) else 'run'} left could not be ended"),
    "node.workspace.orphans_checked": lambda event: (
        f"{'Task' if _from_tes(event) else 'Run'} directories left by a restart "
        f"looked for at start, {event.get('found', 0)} found"),
    "node.runner.isolation_not_required": lambda event: (
        f'Network isolation turned off for the {event.get("runner") or "runner"} runner'),
    "node.runner.network_check": lambda event: (
        f'{event.get("runner") or "Runner"} network check '
        f'{"passed" if event.get("ok") else "failed"}'),
    "node.rems.applied": "REMS application filed in the member's name",
    "node.lslogin.client_refused": lambda event: (
        f'LS Login refused the node\'s own client ({event.get("code") or "?"})'),
    "node.lslogin.client_accepted": "LS Login took the node's own client again",
    "node.token.active": lambda event: (
        f'Node\'s own token for a member held, from request {event.get("request_id") or "?"}'),
    "node.token.rejected": lambda event: (
        f'Node\'s own token for a member refused ({event.get("error") or "?"}); '
        "the member's next request is exchanged again"),
    "node.token.revoked": lambda event: (
        f'Node\'s own token for a member revoked ({event.get("reason") or "?"})'),
    "tes.start": "TES API started",
    "tes.task.created": "TES task created",
    "tes.task.state": lambda event: f'TES task {str(event.get("state") or "?").lower()}',
    "tes.task.refused": "TES task refused",
    "tes.auth.refused": "TES API call refused, no valid token",
    "tes.lock.acquired": lambda event: (
        "TES API took the database over from a stopped listener"
        if event.get("took_over_from") else "TES API took the database"),
    "tes.lock.lost": "TES API lost the database",
}
"""Words for the events that are not a decision, a request check or a run state. A text
or a function of the event. An event with no entry here is shown by `_humanise`, so
a new kind of event is readable before anyone has written its line."""


def _humanise(name):
    words = name.replace(".", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:] if words else "Unnamed event"


def _coordinator_card(session, settings, now):
    status = repo.node_status(session)
    if status is None or status.last_poll_at is None:
        return {"kind": "mute", "headline": "Not connected yet", "detail": None}
    last = fmt.ago(status.last_poll_at, now)
    success = status.last_success_at
    limit = timedelta(seconds=3 * settings.poll_seconds)
    if success is None or now - success > limit:
        since = fmt.minute(success) if success else "the first poll"
        return {"kind": "bad", "headline": f"Offline since {since}",
                "detail": f"Last poll {last}"}
    return {"kind": "ok", "headline": "Online", "detail": f"Last poll {last}"}


GUARANTEE_WORDS = {"enforced": "enforced by the agent",
                   "attested": "left to the backend, not verified",
                   "none": "none"}


def _network_check(session, settings):
    """The API process's check at start, or why there is none."""
    if not settings.network_isolated:
        return None
    status = repo.node_status(session)
    if status is None or status.network_checked_at is None:
        return {"kind": "mute", "text": "Not checked at start yet"}
    when = fmt.minute(status.network_checked_at)
    if status.network_check_ok:
        return {"kind": "ok", "text": f"Checked at start {when}: "
                                      f"{status.network_check_detail}"}
    return {"kind": "bad", "text": f"Check at start failed {when}: "
                                   f"{status.network_check_detail}"}


def _lslogin_client(session, settings):
    """In `own`, LS Login refusing the node's own client: a setting to fix."""
    if settings.member_token != "own":
        return None
    status = repo.node_status(session)
    if status is None or status.lslogin_client_refused is None:
        return None
    return (f"LS Login refuses this node's client ({status.lslogin_client_refused}) "
            f"since {fmt.minute(status.lslogin_client_at)}: check "
            f"BIOCHEF_LS_LOGIN_CLIENT_ID and BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE. "
            f"Requests that need the node's own token wait until it is taken again.")


def _federation_card(session, now):
    latest = repo.latest_federation_list(session)
    if latest is None:
        return {"kind": "mute", "headline": "No signed site list yet", "detail": None}
    detail = f'{compare.plural(len(latest.nodes), "node")} · list v{latest.version}'
    if latest.expires_at <= now:
        # Requests wait unchecked until a current list arrives (7.4).
        return {"kind": "bad",
                "headline": f"Expired since {fmt.minute(latest.expires_at)}",
                "detail": f"{detail} · requests wait unchecked"}
    return {"kind": "ok", "headline": "Up to date", "detail": detail}


def _span(seconds):
    if seconds % 3600 == 0:
        return compare.plural(seconds // 3600, "hour")
    if seconds % 60 == 0:
        return compare.plural(seconds // 60, "minute")
    return compare.plural(seconds, "second")


def _event_text(event):
    name = event.get("event", "")
    if name == "node.decision":
        subject = SUBJECTS.get(event.get("subject_type"), "Subject")
        return f'{subject} {ACTIONS.get(event.get("action"), event.get("action"))}'
    if name == "node.decision.undone":
        return "Decision undone"
    if name == "node.request.checked":
        if event.get("verdict") == "refused":
            return f'Request refused, {CHECK_LABELS.get(event.get("failed_check"), "")}'
        if event.get("verdict") == "joined":
            return "Repeated request joined existing run"
        return "Request accepted"
    if name == "run.state":
        return f'Run {event.get("state")}'
    if name == "unreadable":
        return f'Unreadable line {event.get("line")}'
    label = EVENT_LABELS.get(name)
    if label is not None:
        return label(event) if callable(label) else label
    return _humanise(name)


def _subject_name(session, subject_type, subject_id):
    """What a person calls a version, where the trail has only its number."""
    try:
        number = int(subject_id)
    except (TypeError, ValueError):
        return None
    try:
        if subject_type == "study_version":
            return version_title(session, repo.get_study_version(session, number))
        if subject_type == "workflow_version":
            return workflow_title(repo.get_workflow_version(session, number))
    except NotFound:
        pass            # a trail outlives the rows it names: say the number
    return None


def _audit_row(session, event, undone=None):
    """One line of the trail. `undone` is the decision event an undo takes back."""
    kind, subject_id = event.get("subject_type"), event.get("subject_id")
    if undone is not None:
        kind, subject_id = undone.get("subject_type"), undone.get("subject_id")
    subject = (_subject_name(session, kind, subject_id) or subject_id
               or event.get("request_id") or event.get("run_id") or event.get("runner")
               or event.get("task_id")
               or (f'decision {event["decision_id"]}' if event.get("decision_id")
                   else None) or "n/a")
    when = event.get("at")
    try:
        when = fmt.minute(datetime.fromisoformat(when))
    except (TypeError, ValueError):
        when = "n/a"
    return {"when": when, "event": _event_text(event), "subject": str(subject),
            "by": event.get("user") or event.get("caller") or "agent",
            "signed": "node key" if event.get("signed") else "n/a",
            "bad": event.get("event") == "unreadable"}


def _audit_rows(session, events):
    """The rows of the trail in its own order. An undo names the subject of the
    decision it takes back, which it does not carry, from the event that made it."""
    decided, rows = {}, []
    for event in events:
        undone = None
        if event.get("event") == "node.decision":
            decided[event.get("decision_id")] = event
        elif event.get("event") == "node.decision.undone":
            undone = decided.get(event.get("decision_id"))
        rows.append(_audit_row(session, event, undone))
    return rows


def events_without_decision(session, events):
    """Decision events with no decision behind them (section 8.7).

    An event is written before its transaction commits, so a commit that fails
    leaves one. Matched on more than the id, because SQLite gives the id of a
    rolled back row to the next decision. An undone event cancels the latest
    decision event with that id, since that decision was deleted on purpose.
    """
    open_events = []
    for event in events:
        if event.get("event") == "node.decision":
            open_events.append(event)
        elif event.get("event") == "node.decision.undone":
            for index in range(len(open_events) - 1, -1, -1):
                if open_events[index].get("decision_id") == event.get("decision_id"):
                    del open_events[index]
                    break
    missing = []
    for event in open_events:
        row = session.get(Decision, event.get("decision_id"))
        if row is None or (row.subject_type, row.subject_id, row.action, row.user) != (
                event.get("subject_type"), event.get("subject_id"),
                event.get("action"), event.get("user")):
            missing.append(event)
    return missing


TES_PILLS = {"COMPLETE": "ok", "EXECUTOR_ERROR": "bad", "SYSTEM_ERROR": "bad",
             "CANCELED": "mute", "CANCELING": "warn", "RUNNING": "info",
             "INITIALIZING": "info", "QUEUED": "mute"}
TES_TASKS_SHOWN = 10


def _tes_card(session, now, events=(), settings=None):
    """The TES API as the database tells it: is it there, and what has it been sent.

    Read only, and only what a list needs. A task's command and logs are not read at
    all: they belong to whoever sent it, and the node's page is not where they go.
    """
    lease = repo.tes_listener(session)
    alive = (lease is not None and
             now < lease.heartbeat_at + timedelta(seconds=TES_LEASE_SECONDS))
    if lease is None:
        headline, kind = "Not running", "mute"
        lines = ["No TES API has held this database."]
    elif alive:
        headline, kind = "Running", "ok"
        lines = [f"Since {fmt.minute(lease.started_at)} · pid {lease.pid} on {lease.host}",
                 f"Last heard from {fmt.ago(lease.heartbeat_at, now)}"]
    else:
        headline, kind = "Not running", "bad"
        lines = [f"Last held by pid {lease.pid} on {lease.host}, since "
                 f"{fmt.minute(lease.started_at)}",
                 f"Last heard from {fmt.minute(lease.heartbeat_at)}"]
    counts = repo.tes_task_counts(session)
    tasks = []
    for row in repo.latest_tes_tasks(session, TES_TASKS_SHOWN):
        name, _, digest = row.image.partition("@")
        tasks.append({"when": fmt.minute(row.created_at), "id": row.id[:8],
                      "name": row.name, "owner": row.owner,
                      "image": f"{name}@{fmt.short_digest(digest)}" if digest else name,
                      "state": row.state, "pill": TES_PILLS.get(row.state, "mute")})
    return {"headline": headline, "kind": kind, "lines": lines,
            "left_behind": (_left_behind(events, settings, tes=True)
                            if settings is not None else None),
            "counts": [(state, counts[state], TES_PILLS[state])
                       for state in TES_STATES if counts.get(state)],
            "total": sum(counts.values()), "tasks": tasks}


def _from_tes(event):
    return event.get("source") == "tes"


def _whose_directory(event):
    return "Task directory" if _from_tes(event) else "Run directory"


def _moment(text):
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None else None


def _clock(moment, start):
    """11:07 on the day of the start, 8 Dec 11:07 on another."""
    return f"{moment:%H:%M}" if moment.date() == start.date() else fmt.minute(moment)


def _left_behind(events, settings, tes=False):
    """What the last start of one process found, and what became of it (6.5, 14.4).

    Read from the audit trail, so it stays until the next start: that start's
    `node.workspace.orphans_checked`, the directories it found just before it, and
    what was written about them afterwards. `tes` picks the listener's events
    (source "tes"), otherwise the API process's.
    """
    what = "task" if tes else "run"
    if not settings.run_root:
        return ("text-muted", f"Not looked for: BIOCHEF_RUN_ROOT is not set, so {what} "
                "directories are in the system's shared temporary directory")
    mine = [event for event in events if _from_tes(event) == tes]
    starts = [number for number, event in enumerate(mine)
              if event.get("event") == "node.workspace.orphans_checked"]
    start_event = mine[starts[-1]] if starts else None
    start = _moment(start_event.get("at")) if start_event else None
    if start is None:
        return ("text-muted", "Not looked for yet: no start is in the audit trail")
    when = fmt.minute(start)
    count = start_event.get("found") or 0
    if not isinstance(count, int) or count < 1:
        return ("", f"None found at the last start ({when})")
    before = mine[starts[-2] + 1 if len(starts) > 1 else 0:starts[-1]]
    found = [event for event in before
             if event.get("event") == "node.workspace.orphan_found"][-count:]
    names = {event.get("directory") for event in found}
    removed, still, kept = [], 0, 0
    for event in mine[starts[-1] + 1:]:
        if event.get("directory") not in names:
            continue
        kind = event.get("event")
        if kind == "node.workspace.orphan_removed":
            removed.append(_moment(event.get("at")))
        elif kind == "node.workspace.orphan_not_removed":
            still += 1
        elif kind == "node.workspace.orphan_kept":
            kept += 1
        else:
            continue
        names.discard(event.get("directory"))
    head = f"{count} found at the last start ({when})"
    removed = [moment for moment in removed if moment is not None]
    if names:
        due = [_moment(event.get("remove_at")) for event in found
               if event.get("directory") in names]
        due = [moment for moment in due if moment is not None]
        tail = f", removed by {_clock(max(due), start)}" if due else ", waiting"
        return ("text-warn", head + tail)
    if removed and not still and not kept:
        return ("", f"{head}, removed at {_clock(max(removed), start)}")
    parts = []
    if removed:
        parts.append(f"{len(removed)} removed at {_clock(max(removed), start)}")
    if still:
        parts.append(f"{still} still on disk")
    if kept:
        parts.append(f"{kept} left in place")
    return ("text-bad" if still else "", f"{head}: {', '.join(parts)}")


def _not_removed(session, settings):
    """Left-behind directories that stayed on disk when removed (6.5), with whose."""
    if not settings.run_root:
        return []
    return [f"{os.path.basename(row.path)} · "
            f"{'TES listener' if row.kind.startswith('tes_') else 'API process'}"
            for row in workspace_records.leftover_workspace_dirs(session)
            if row.removal_failed_at is not None]


MEMBER_TOKEN_TEXT = {
    "none": "None: the data is inside the TRE, and REMS decides",
    "request": "With each request: used for that run, then dropped",
    "own": "The node's own: exchanged from a request, renewed, revoked when the study ends",
}
MEMBER_TOKEN_UNSET = "Not set: the node does not start without BIOCHEF_MEMBER_TOKEN"


def node_page(session, settings, keys, events, now):
    orphans = events_without_decision(session, events)
    rows = _audit_rows(session, events)
    return {
        "signing": keys.signing_fingerprint, "encryption": keys.encryption_fingerprint,
        "signing_short": short_fingerprint(keys.signing_fingerprint),
        "encryption_short": short_fingerprint(keys.encryption_fingerprint),
        "federation": _federation_card(session, now),
        "coordinator": _coordinator_card(session, settings, now),
        "runner": settings.runner, "busy": repo.count_busy_runs(session),
        "slots": settings.max_concurrent_runs, "isolated": settings.network_isolated,
        "guarantees": [(aspect.capitalize(), GUARANTEE_WORDS[value], value)
                       for aspect, value in settings.guarantees],
        "network_check": _network_check(session, settings),
        "require_isolation": settings.require_network_isolation,
        "member_token": MEMBER_TOKEN_TEXT.get(settings.member_token, MEMBER_TOKEN_UNSET),
        "lslogin_client": _lslogin_client(session, settings),
        "egress": ("Through the TRE airlock", "review in the agent")
        if settings.egress_mode == "airlock"
        else ("Review in the agent", "through the TRE airlock"),
        "bindings": ("Config file and this page", "config file only")
        if settings.bindings_from_ui
        else ("Config file only", "config file and this page"),
        "root": settings.local_root or "Not set",
        "left_behind": _left_behind(events, settings),
        "not_removed": _not_removed(session, settings),
        "retention": (f"Kept {_span(settings.keep_outputs_seconds)}, at most "
                      f"{settings.max_retained_runs} runs, then deleted"),
        "signatures": SIGNING_TEXT.get(settings.signing_mode, settings.signing_mode),
        "tes": _tes_card(session, now, events, settings),
        "events": list(reversed(rows))[:AUDIT_ROWS],
        "orphans": [_audit_row(session, event) for event in orphans],
        "orphan_ids": [event.get("decision_id") for event in orphans],
    }


# Datasets


def _used_by(session, dataset_id, versions):
    names = []
    for version in versions:
        if dataset_id in version.datasets:
            title = version_title(session, version)
            pending = version.state == VersionState.PENDING.value
            names.append(f"{title} (in Inbox)" if pending else title)
    return ", ".join(names) or "no approved study"


def dataset_page(session):
    versions = repo.open_versions(session)
    bound = repo.dataset_bindings(session)
    rows = [{"id": row.dataset_id, "type": row.type, "location": row.location,
             "visa_value": row.visa_value,
             "used_by": _used_by(session, row.dataset_id, versions),
             # Only a dataset a pending or approved study names can be bound or
             # rebound from the page (node.datasets.bind), so only then is Edit offered.
             "named": any(row.dataset_id in version.datasets for version in versions),
             "locked": row.source == "config", "bound_by": row.bound_by}
            for row in bound]
    known = {row.dataset_id for row in bound}
    waiting, seen = [], set()
    for version in versions:
        for dataset_id in version.datasets:
            if dataset_id not in known and dataset_id not in seen:
                seen.add(dataset_id)
                state = (", in the Inbox"
                         if version.state == VersionState.PENDING.value else "")
                waiting.append({"id": dataset_id, "named_by":
                                f"{version_title(session, version)}{state}"})
    return {"rows": rows, "waiting": waiting}


# Workflow version


def _version_key(text):
    parts = []
    for part in (text or "").split("."):
        parts.append(int(part) if part.isdigit() else 0)
    return parts


def baseline(session, workflow):
    """The approved version of the same workflow to compare with, if it has a name."""
    if not workflow.name:
        return None
    candidates = [row for row in
                  repo.workflow_versions(session, workflow.study_version_id)
                  if row.id != workflow.id and row.name == workflow.name
                  and row.state == VersionState.APPROVED.value]
    if not candidates:
        return None

    def closeness(row):
        # Parameter variants share a version: compare with the one nearest this.
        return (_version_key(row.version),
                -len(compare.step_diff(row.steps, workflow.steps)))

    return max(candidates, key=closeness)


def _step_view(step, tag, index):
    return {"index": index, "id": step["id"], "repo": step["repo"],
            "digest": fmt.short_digest(step["digest"]),
            "reference": f'{step["repo"]}@{fmt.short_digest(step["digest"])}',
            "signature": step.get("signature"), "tag": tag,
            "description": step.get("description"),
            "params": sorted((step.get("paramValues") or {}).items())}


def workflow_page(session, workflow, step_index=None):
    version = repo.get_study_version(session, workflow.study_version_id)
    base = baseline(session, workflow)
    tags = compare.step_tags(base.steps, workflow.steps) if base else {}
    steps = [_step_view(step, tags.get(step["id"]), index)
             for index, step in enumerate(workflow.steps)]
    if step_index is None or not 0 <= step_index < len(steps):
        changed = [step for step in steps
                   if step["tag"] not in (None, "unchanged")]
        step_index = changed[0]["index"] if changed else 0
    pending = workflow.state == VersionState.PENDING.value
    blocker = None
    if pending and version.state != VersionState.APPROVED.value:
        blocker = (f"Its study version, v{version.version}, is "
                   f"{STATE_LABELS[version.state].lower()}. A workflow can be "
                   f"approved only under an approved study version.")
    title = workflow_title(workflow)
    base_title = workflow_title(base) if base else None
    base_version = base.version if base else None
    return {
        "id": workflow.id, "title": title, "pending": pending,
        "state": STATE_LABELS[workflow.state], "pill": STATE_PILLS[workflow.state],
        "kicker": ("Workflow version · waiting for this node" if pending
                   else f"Workflow version · {STATE_LABELS[workflow.state].lower()}"),
        "digest": fmt.short_digest(workflow.digest),
        "approved_before": _approved_before(session, workflow),
        "study_title": version_title(session, version),
        "study_href": f"/ui/studies/{workflow.study_id}",
        "base_title": base_title, "base_version": base_version,
        "steps": steps, "selected": steps[step_index] if steps else None,
        "datasets": version.datasets,
        "changes": compare.step_diff(base.steps, workflow.steps) if base else None,
        "blocker": blocker, "approve_label": f"Approve {workflow.version or title} and sign",
        "approve_note": (
            f"{base_version} stays approved. Requests name the hash they want, so "
            f"each runs only the version it asked for." if base else None),
        "status": status_of(session, SubjectType.WORKFLOW_VERSION, workflow),
    }


TOKEN_ERRORS = {
    "invalid_token": "LS Login refused it: it was revoked, or a copy was renewed elsewhere",
    "invalid_grant": "LS Login refused it: it was revoked, or a copy was renewed elsewhere",
    "renewal_interrupted": "a renewal was cut short, and LS Login now refuses it",
    "wrong_member": "it belongs to someone other than this member",
    "cannot_open": "it does not open with this node's key",
    "id_token_invalid": "LS Login's answer did not pass its checks",
}


def token_alerts(session):
    """The node's own tokens (`own` mode) LS Login refused, until a newer one is held.

    Nothing waits on the member: their next request is exchanged again. The alert
    is for the data manager, since a copy renewed elsewhere means the token left.
    """
    alerts = []
    for row in repo.rejected_tokens(session):
        newer = repo.current_token(session, row.study_version_id, row.member)
        if newer is not None and newer.id > row.id:
            continue    # a later request was exchanged for a new one
        version = repo.get_study_version(session, row.study_version_id)
        labels, _ = _labels(session, version)
        alerts.append(f"This node's token for {labels.get(row.member, UNKNOWN_MEMBER)} in "
                      f"{version_title(session, version)} v{version.version} stopped working: "
                      f"{TOKEN_ERRORS.get(row.error, row.error)}. Their next request is "
                      f"exchanged for a new one.")
    return alerts

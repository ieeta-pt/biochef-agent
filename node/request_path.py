"""From a stored request to a run (SPEC.md, section 6.3 check 10, and 6.8).

For each request not checked yet, the tick:

1. runs checks 1 to 9 alone (node/verify.before_check_10). A request that fails
   one is refused there: its token is never opened, LS Login and REMS are never
   asked, and nothing is exchanged;
2. does check 10 the way the node's member token mode says (node/member_token.py):
   - `none`: REMS alone. The member's own application for this version is
     approved, and REMS, asked as the member, entitles them to each dataset;
   - `request`: the access token sealed beside the request opens with this node's
     key and is the one whose digest the member signed (token_digest). LS Login's
     UserInfo says whose it is, which must be the member, and gives their
     Passport. Then REMS, as in `none`, if it is set;
   - `own`: the same token, exchanged for one of the node's own the first time
     (node/tokens.py), and the node's token used from then on.
   A token that fails any of this refuses the request as `token_invalid`, and
   REMS is not asked. An application REMS shows as revoked, or as approved while
   it no longer entitles the member to a dataset, refuses it as `access_revoked`,
   and anything else as `visa_missing`. LS Login or REMS out of reach leaves it for the next
   tick. All of it before any transaction, and the payload's own `visas` are
   ignored;
3. lists the files of the request's datasets, still outside the transaction;
4. runs the eleven checks with what it fetched, and records the verdict. Check 11
   also refuses a workflow whose inputs those files do not give. The sealed token
   is cleared from the request in the same transaction: it is not needed again;
5. for an accepted request, starts the run in this process with the inputs matched.

In `own`, LS Login refusing the node's own client (lslogin.ClientRejected) is a
configuration problem, not the member's: the request waits, and the Node screen
says so until LS Login takes the client again.

The payload says which dataset each input node of the workflow reads, in
`inputs`: {"input-1766432000000": {"dataset": "silo-a-reads"}}, one entry for each
input node with an edge and no other, each naming a dataset of the request. The
input node takes that dataset's one file; from a dataset of several files, the one
named after the node, by the rule below. Each dataset's files stay its own, so two
datasets may hold files of the same name.

A payload without `inputs`, or with `{}`, follows the earlier convention: each
input node takes the one file, among all the datasets' files, named after it
(`reads` takes `reads` or `reads.fastq`), and two datasets may not hold files of
the same name. Anything else in `inputs`, or anything that does not give exactly
one file, is refused as dataset_not_bound, never guessed. A folder's hidden files,
those whose name starts with a dot, are never listed. Folder bindings are read under BIOCHEF_LOCAL_ROOT and
`sda` bindings from the archive with the member's access token: in `request` the
one from the request, held in memory for the run's staging; in `own` one the vault
gives at each fetch, with at least STAGING_MARGIN seconds left. It is never in the
environment, the workspace, the manifest or a log. An archive that refuses the
token or cannot be reached while a run stages its files fails that run, with the
reason: the member sends a new request, with a new token.
"""

import hashlib
import logging
import os

import audit
import datasource
from datasource import DataSourceError
from node import age, datasets, lslogin, member_token, rems as rems_client, requests, tokens
from node import verify as checks
from node.sda import ArchiveUnavailable
from node.verify import Outcome
from store import db, repo
from store.states import RefusalCode

logger = logging.getLogger(__name__)

STAGING_MARGIN = 300
"""Seconds an access token must have left when an archive fetch asks for it."""

EVENT_CLIENT_REFUSED = "node.lslogin.client_refused"
EVENT_CLIENT_ACCEPTED = "node.lslogin.client_accepted"

_UNREAD = object()


class CheckedAgain(Exception):
    """A request refused at checks 1 to 9 passed them when its verdict was written:
    something changed in between. Nothing is written; it is checked on the next tick."""


class NotReached:
    """Check 10 for a request already refused at checks 1 to 9. Never reached."""

    def allow(self, *_):
        raise CheckedAgain()


class Fetched:
    """Check 10 with the visas the node fetched itself, and REMS's entitlement.

    With no visa check (`none`), REMS's entitlement is all of it. `refusal` is the
    code a request refused here gets: why it was not entitled, which the token and
    REMS said, or None for visa_missing.
    """

    def __init__(self, check, visas, entitled, refusal=None):
        self._check, self._visas, self._entitled = check, visas, entitled
        self.refusal = None if entitled else refusal

    def allow(self, _carried, ls_aai_id, values, now):
        if not self._entitled:
            return False
        return self._check is None or self._check.allow(self._visas, ls_aai_id, values, now)


class NoRequestToken(Exception):
    """The request's sealed token is missing, does not open, or is not the one signed."""


def open_request_token(keys, request):
    """The access token sealed beside `request`, as text, once it matches token_digest."""
    sealed, signed = request.sealed_token, request.token_digest
    if sealed is None or signed is None:
        raise NoRequestToken("the request has no sealed token, or does not name one")
    if "sha256:" + hashlib.sha256(sealed).hexdigest() != signed:
        raise NoRequestToken("the sealed token is not the one the member signed")
    try:
        return age.decrypt(keys, sealed).decode()
    except Exception:
        raise NoRequestToken("the sealed token does not open with this node's key") from None


class RequestInputs(datasource.DataSource):
    """The source a request's run reads from: folder files and archive files.

    It keeps no token. `token_for()` gives one at each archive fetch, when the run
    stages that file, not when the request was checked.
    """

    name = "request"

    def __init__(self, sda=None, token_for=None):
        self._sda, self._token_for = sda, token_for

    def fetch(self, ws, name, spec):
        kind, item = spec
        if kind == datasets.SDA:
            try:
                token = self._token_for()
            except (tokens.NoToken, lslogin.Unavailable) as failure:
                raise DataSourceError(f"no access token for the archive: "
                                      f"{type(failure).__name__}") from None
            try:
                self._sda.fetch(ws, name, item, token)
            except ArchiveUnavailable as failure:
                # Fails the run rather than wait: in `request` the token would not
                # outlast a long wait anyway. The member sends a new request.
                raise DataSourceError(f"staging {name!r}: {failure}") from None
            return
        with open(item, "rb") as handle:
            ws.write_stream(name, handle)


def _input_names(workflow):
    """Each input slot the workflow expects, with the id of its input node."""
    inputs = {node.get("id") for node in workflow.get("nodes", [])
              if node.get("type") == "inputWorkflowNode"}
    return {f"{edge['source']}-{edge['sourceHandle']}": edge["source"]
            for edge in workflow.get("edges", []) if edge.get("source") in inputs}


def _named_after(node_id, files):
    return [spec for name, spec in files.items()
            if name == node_id or name.split(".", 1)[0] == node_id]


def match_inputs(workflow, files):
    """[(slot, spec)] for `files` ({name: spec}), by the convention above."""
    if not isinstance(workflow, dict):
        raise DataSourceError("the workflow is not an object")
    slots = _input_names(workflow)
    matched = []
    for slot, node_id in sorted(slots.items()):
        found = _named_after(node_id, files)
        if len(found) != 1:
            raise DataSourceError(f"input {node_id!r}: {len(found)} dataset files are named "
                                  f"after it, and it needs exactly one")
        matched.append((slot, found[0]))
    return matched


def match_mapped(workflow, inputs, by_dataset):
    """[(slot, spec)] for the payload's `inputs`, from each dataset's own files.

    `by_dataset` is {dataset: {name: spec}}, for the datasets the request names.
    """
    if not isinstance(workflow, dict):
        raise DataSourceError("the workflow is not an object")
    slots = _input_names(workflow)
    wanted = set(slots.values())
    if set(inputs) != wanted:
        raise DataSourceError(f"inputs names {sorted(map(str, inputs))}, and the workflow's "
                              f"input nodes with edges are {sorted(wanted)}")
    chosen = {}
    for node_id, entry in inputs.items():
        if not isinstance(entry, dict) or set(entry) != {"dataset"}:
            raise DataSourceError(f"input {node_id!r}: an entry is {{\"dataset\": ...}} "
                                  f"and nothing else")
        dataset = entry["dataset"]
        if not isinstance(dataset, str) or dataset not in by_dataset:
            raise DataSourceError(f"input {node_id!r}: the request names no such dataset")
        files = by_dataset[dataset]
        found = list(files.values()) if len(files) == 1 else _named_after(node_id, files)
        if len(found) != 1:
            raise DataSourceError(f"input {node_id!r}: dataset {dataset!r} has {len(files)} "
                                  f"files and {len(found)} named after it, and it needs "
                                  f"exactly one")
        chosen[node_id] = found[0]
    return [(slot, chosen[node_id]) for slot, node_id in sorted(slots.items())]


def _merged(by_dataset):
    """Every dataset's files in one {name: spec}, as the earlier convention reads them."""
    files = {}
    for found in by_dataset.values():
        clash = set(found) & set(files)
        if clash:
            raise DataSourceError(f"two datasets hold a file named {sorted(clash)[0]!r}")
        files.update(found)
    return files


class Inputs:
    """The rest of check 11: the files of the request's datasets give every input.

    `files` is {dataset: {name: spec}}. The files are listed before the check,
    outside any transaction. A listing that failed is a refusal too, with its
    reason kept for the log.
    """

    def __init__(self, files, problem=None):
        self.files, self.problem, self.matched = files, problem, None

    def match(self, payload):
        """Whether the payload's workflow gets its inputs, by its `inputs` if any."""
        if self.files is None:
            self.problem = self.problem or "the datasets' files were not listed"
            return False
        workflow = payload.get("workflow")
        mapped = payload.get("inputs", {})
        try:
            if not isinstance(mapped, dict):
                raise DataSourceError("inputs is not an object")
            if mapped:
                found = match_mapped(workflow, mapped, self.files)
            else:
                found = match_inputs(workflow, _merged(self.files))
        except DataSourceError as failure:
            self.problem = str(failure)
            return False
        self.matched = [(RequestInputs.name, slot, spec) for slot, spec in found]
        return True


class RequestPath:
    """The tick's part for requests. `start` runs a workflow and returns its run id.

    `mode` is the node's member token mode. `client` (LS Login) and `visa_check`
    are for `request` and `own`, `vault` for `own` only; `rems` is required in `none`.
    """

    def __init__(self, bind, keys, *, node, mode, rems, start, client=None, vault=None,
                 visa_check=None, sda=None, local_root=None, can_start=None):
        if mode not in member_token.MODES:
            raise ValueError(f"unknown member token mode {mode!r}")
        if mode == member_token.NONE and rems is None:
            raise ValueError("a node in none checks requests with REMS alone: set BIOCHEF_REMS_URL")
        if mode != member_token.NONE and (client is None or visa_check is None):
            raise ValueError(f"a node in {mode} reads Passports: it needs LS Login and visa settings")
        if mode == member_token.OWN and vault is None:
            raise ValueError("a node in own keeps its own tokens: it needs a vault")
        self.bind, self.keys, self.node, self.mode = bind, keys, node, mode
        self.vault, self.client, self.rems = vault, client, rems
        self.visa_check, self.start = visa_check, start
        # Requests wait unchecked while no run could start: one accepted then would
        # never run.
        self.can_start = can_start or (lambda: True)
        self.sda = sda
        self.local_root = local_root
        # What the Node screen last showed about the node's own client (own only).
        self._client_shown = _UNREAD

    def tick(self, now=None):
        now = now or repo.utcnow()
        try:
            self._requests(now)
        finally:
            self._record_client(now)

    def _requests(self, now):
        self._settle_unstarted(now)
        with db.reading(self.bind) as session:
            if repo.site_list_expired(session, now):
                return      # held, unchecked, until the site list is current (7.4)
            waiting = [row.request_id for row in repo.unchecked_requests(session)]
        for request_id in waiting:
            if not self.can_start():
                return
            try:
                self._one(request_id, now)
            except lslogin.ClientRejected as refused:
                # The node's own client, not the member: the Node screen says so.
                logger.warning("request %s waits: LS Login refuses the node's client (%s)",
                               request_id, refused)
            except (lslogin.Unavailable, rems_client.Unavailable, rems_client.RemsError,
                    ArchiveUnavailable) as failure:
                # LS Login, REMS or the archive is down, or REMS refused a call:
                # checked on the next tick.
                logger.warning("request %s waits: %s", request_id, type(failure).__name__)
            except CheckedAgain:
                logger.info("request %s changed while it was checked; checked again "
                            "on the next tick", request_id)
            except Exception:                            # noqa: BLE001
                # One request's error leaves it unchecked, and the others go on.
                logger.exception("request %s could not be checked; it waits", request_id)

    def _record_client(self, now):
        """In `own`, whether LS Login took the node's own client at its last answer,
        for the Node screen. Written, and audited, only when that changes."""
        if self.vault is None:
            return
        answer = self.vault.client.client_answer
        if answer is None:
            return      # LS Login has not answered the node's client yet
        refused = None if answer == lslogin.CLIENT_ACCEPTED else answer
        with db.writing(self.bind) as session:
            if self._client_shown is _UNREAD:
                status = repo.node_status(session)
                self._client_shown = None if status is None else status.lslogin_client_refused
            if refused == self._client_shown:
                return
            repo.record_lslogin_client(session, refused=refused, now=now)
        if refused is None:
            audit.record(EVENT_CLIENT_ACCEPTED)
        else:
            audit.record(EVENT_CLIENT_REFUSED, code=refused)
        self._client_shown = refused

    def _subject(self, request_id):
        with db.reading(self.bind) as session:
            request = repo.get_request(session, request_id)
            version = repo.study_version_named(session, request.study_id,
                                               request.study_version)
            key = None if version is None else next(
                (k for k in repo.member_keys(session, version.id)
                 if k.member == request.member), None)
            bindings = {d: repo.dataset_binding(session, d) for d in request.datasets}
            applied = key is not None and (self.rems is None or repo.rems_approved(
                session, version, key.member))
            revoked = key is not None and self.rems is not None and repo.rems_revoked(
                session, version, key.member)
            acceptance = key and repo.acceptance_of(session, version.id, key.member)
            app_id = acceptance.rems_application_id if acceptance else None
        return request, version, key, applied, revoked, app_id, bindings

    def _token(self, request, version, key, now):
        """(access token, visas) for check 10, or (None, []) when the token fails it.

        Unavailable (LS Login out of reach) goes up: the request waits.
        """
        try:
            access = open_request_token(self.keys, request)
        except NoRequestToken as failure:
            logger.warning("request %s: %s", request.request_id, failure)
            return None, []
        try:
            if self.mode == member_token.OWN:
                try:
                    access = self.vault.access_for(version.id, key.member, now)
                except tokens.NoToken:
                    access = self.vault.exchange_for(
                        version.id, key.member, ls_aai_id=key.ls_aai_id,
                        request_id=request.request_id, access_token=access,
                        ends_at=version.ends_at, now=now)
                return access, self.client.passport(access)
            sub, visas = self.client.member(access)
        except (tokens.NoToken, lslogin.TokenRejected) as failure:
            logger.warning("request %s: the member's token: %s", request.request_id,
                           type(failure).__name__)
            return None, []
        if sub != key.ls_aai_id:
            logger.warning("request %s: the sealed token is someone else's",
                           request.request_id)
            return None, []
        return access, visas

    def _entitled(self, key, applied, revoked, app_id, bindings):
        """(entitled, the refusal code when not). Without REMS, always entitled.

        An application REMS shows as revoked is access_revoked without asking REMS
        about any dataset, and one not approved is visa_missing. Then each bound
        dataset, in the order the request names them, and the first that fails
        decides: no visa value is visa_missing, and REMS no longer entitling the
        member is what their application says now (_no_longer_entitled).
        """
        if self.rems is None:
            return True, None
        if revoked:
            return False, RefusalCode.ACCESS_REVOKED
        if not applied:
            return False, RefusalCode.VISA_MISSING
        for row in bindings.values():
            if row is None:
                continue        # check 11 says what is wrong with it
            if not row.visa_value:
                return False, RefusalCode.VISA_MISSING
            if not self.rems.entitled(key.ls_aai_id, row.visa_value):
                return False, self._no_longer_entitled(key, app_id)
        return True, None

    def _no_longer_entitled(self, key, app_id):
        """The code for a member REMS does not entitle, whose application the node
        last read as approved. The intake reads it once a minute at most and
        entitlements are asked live, so the application is read again: closed in
        between, it is visa_missing, as it is once the intake has read it.

        REMS out of reach goes up: the request waits.
        """
        state = self.rems.state(key.ls_aai_id, app_id)
        if state in (rems_client.APPROVED, rems_client.REVOKED):
            return RefusalCode.ACCESS_REVOKED
        return RefusalCode.VISA_MISSING

    def _one(self, request_id, now):
        with db.reading(self.bind) as session:
            early, _ = checks.before_check_10(repo.get_request(session, request_id),
                                              session, self.keys, now, node=self.node)
        if early is not None:
            # Refused at checks 1 to 9: nothing below runs for it.
            self._verdict(request_id, NotReached(), Inputs(None), now)
            return
        (request, version, key, applied, revoked, app_id,
         bindings) = self._subject(request_id)
        visas, entitled, token, refusal = [], False, None, None
        inputs = Inputs(None)
        if version is not None and key is not None:
            if self.mode != member_token.NONE:
                token, visas = self._token(request, version, key, now)
            if self.mode != member_token.NONE and token is None:
                refusal = RefusalCode.TOKEN_INVALID      # REMS is not asked
            else:
                entitled, refusal = self._entitled(key, applied, revoked, app_id,
                                                   bindings)
            if entitled and None not in bindings.values():
                inputs = self._listing(bindings, token)
        result = self._verdict(request_id,
                               Fetched(self.visa_check, visas, entitled, refusal),
                               inputs, now)
        if result is not None and inputs.problem and result.outcome is Outcome.REFUSED:
            logger.warning("request %s: its inputs: %s", request_id, inputs.problem)
        if result is None or result.outcome is not Outcome.ACCEPTED:
            return
        workflow = result.payload["workflow"]
        source = RequestInputs(self.sda, self._staging_token(version.id, key.member, token))
        # The task that brought the request, for the run's audit events. A request
        # delivered by file has none.
        with db.reading(self.bind) as session:
            task = repo.task_for_request(session, request_id)
        try:
            run_id = self.start(request_id, workflow, inputs.matched,
                                {RequestInputs.name: source},
                                task_id=task.task_id if task else None,
                                attempt=task.attempt if task else None)
        except Exception:                            # noqa: BLE001
            logger.exception("request %s was accepted but its run did not start", request_id)
            with db.writing(self.bind) as session:
                self._settle(session, request_id, now)
            return
        with db.writing(self.bind) as session:
            repo.link_run(session, request_id, run_id)

    def _settle_unstarted(self, now):
        """Accepted requests with no run, left by an earlier process that stopped
        between the verdict and the run. The tick is sequential, so none of them is
        being started now. Each ends as a run with SYSTEM_ERROR: the member sends a
        new request."""
        with db.writing(self.bind) as session:
            for row in repo.accepted_without_run(session):
                logger.warning("request %s was accepted and its run never started; "
                               "it ends with SYSTEM_ERROR", row.request_id)
                self._settle(session, row.request_id, now)

    @staticmethod
    def _settle(session, request_id, now):
        run_id = repo.settle_unstarted(session, request_id, now)
        audit.record(requests.EVENT_RUN_NOT_STARTED, request_id=request_id, run_id=run_id)

    def _verdict(self, request_id, visas, inputs, now):
        """Run the checks and record the verdict. The sealed token is cleared in the
        same transaction: it is not needed again, whatever the verdict."""
        with db.writing(self.bind) as session:
            result = requests.check(session, self.keys, request_id, node=self.node,
                                    visas=visas, inputs=inputs, now=now)
            repo.get_request(session, request_id).sealed_token = None
        return result

    def _staging_token(self, version_id, member, token):
        """What the run's source asks at each archive fetch: in `own` the vault, with
        STAGING_MARGIN; in `request` the request's token, held in memory only."""
        if self.mode == member_token.OWN:
            return lambda: self.vault.access_for(version_id, member, valid_for=STAGING_MARGIN)
        if token is None:
            return None
        return lambda: token

    def _listing(self, bindings, token):
        """The datasets' files for check 11. An outage is raised: the request waits."""
        try:
            return Inputs(self._files(bindings, token))
        except ArchiveUnavailable:
            raise
        except (DataSourceError, datasets.BindingError, OSError) as failure:
            return Inputs(None, problem=str(failure))

    def _files(self, bindings, token):
        """{dataset: {name: spec}}: each dataset's own files."""
        files = {}
        for dataset_id, row in bindings.items():
            if row.type == datasets.SDA:
                if self.mode == member_token.NONE:
                    raise DataSourceError("an sda binding reads the archive with the "
                                          "member's token, which a node in none never has")
                if self.sda is None:
                    raise DataSourceError("sda bindings need BIOCHEF_SDA_URL")
                found = {f.name: (datasets.SDA, f) for f in self.sda.files(row.location, token)}
            else:
                folder = datasets.check_location(self.local_root, row.location)
                # Resolved under the folder, so a symlink cannot lead out of it.
                found = {name: (datasets.LOCALPATH,
                                datasource.resolve_under_root(folder, name))
                         for name in sorted(os.listdir(folder))
                         if not name.startswith(".")
                         and os.path.isfile(os.path.join(folder, name))}
            files[dataset_id] = found
        return files

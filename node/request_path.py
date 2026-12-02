"""From a stored request to a run (SPEC.md, section 6.3 check 10, and 6.8).

For each request not checked yet, the tick:

1. renews the member's token (node/tokens.py), reads their Passport from LS Login
   and asks REMS, as the member, that they are still entitled to each dataset. The
   member's own REMS application for this version must be approved too: REMS
   entitles per dataset, so another version's approval would count otherwise.
   All of it before any transaction, and the payload's own `visas` are ignored;
2. lists the files of the request's datasets, still outside the transaction;
3. runs the eleven checks with what it fetched, and records the verdict. Check 11
   also refuses a workflow whose inputs those files do not give;
4. for an accepted request, starts the run in this process with the inputs matched.

Inputs follow a provisional convention until the payload maps them (coordinator
follow-up): each input node of the workflow takes the one dataset file named after
it (`reads` takes `reads` or `reads.fastq`). Anything it cannot match is refused,
never guessed. Folder bindings are read under BIOCHEF_LOCAL_ROOT and
`sda` bindings from the archive with the member's access token. The run's source
holds none: each archive fetch asks the vault for one with at least
STAGING_MARGIN seconds left, uses it for that file and lets it go. It is never in
the environment, the workspace, the manifest or a log.
"""

import logging
import os

import datasource
from datasource import DataSourceError
from node import datasets, lslogin, rems as rems_client, requests, tokens
from node.sda import ArchiveUnavailable
from node.verify import Outcome
from store import db, repo

logger = logging.getLogger(__name__)

STAGING_MARGIN = 300
"""Seconds an access token must have left when an archive fetch asks for it."""


class Fetched:
    """Check 10 with the visas the node fetched itself, and REMS's entitlement."""

    def __init__(self, check, visas, entitled):
        self._check, self._visas, self._entitled = check, visas, entitled

    def allow(self, _carried, ls_aai_id, values, now):
        return self._entitled and self._check.allow(self._visas, ls_aai_id, values, now)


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
            self._sda.fetch(ws, name, item, token)
            return
        with open(item, "rb") as handle:
            ws.write_stream(name, handle)


def _input_names(workflow):
    """Each input slot the workflow expects, with the id of its input node."""
    inputs = {node.get("id") for node in workflow.get("nodes", [])
              if node.get("type") == "inputWorkflowNode"}
    return {f"{edge['source']}-{edge['sourceHandle']}": edge["source"]
            for edge in workflow.get("edges", []) if edge.get("source") in inputs}


def match_inputs(workflow, files):
    """[(slot, spec)] for `files` ({name: spec}), by the convention above."""
    if not isinstance(workflow, dict):
        raise DataSourceError("the workflow is not an object")
    slots = _input_names(workflow)
    matched = []
    for slot, node_id in sorted(slots.items()):
        found = [spec for name, spec in files.items()
                 if name == node_id or name.split(".", 1)[0] == node_id]
        if len(found) != 1:
            raise DataSourceError(f"input {node_id!r}: {len(found)} dataset files are named "
                                  f"after it, and it needs exactly one")
        matched.append((slot, found[0]))
    return matched


class Inputs:
    """The rest of check 11: the files of the request's datasets give every input.

    The files are listed before the check, outside any transaction. A listing that
    failed is a refusal too, with its reason kept for the log.
    """

    def __init__(self, files, problem=None):
        self.files, self.problem, self.matched = files, problem, None

    def match(self, workflow):
        if self.files is None:
            self.problem = self.problem or "the datasets' files were not listed"
            return False
        try:
            self.matched = [(RequestInputs.name, slot, spec)
                            for slot, spec in match_inputs(workflow, self.files)]
        except DataSourceError as failure:
            self.problem = str(failure)
            return False
        return True


class RequestPath:
    """The tick's part for requests. `start` runs a workflow and returns its run id."""

    def __init__(self, bind, keys, *, node, vault, client, rems, visa_check, start,
                 sda=None, local_root=None, can_start=None):
        self.bind, self.keys, self.node = bind, keys, node
        self.vault, self.client, self.rems = vault, client, rems
        self.visa_check, self.start = visa_check, start
        # Requests wait unchecked while no run could start: one accepted then would
        # never run.
        self.can_start = can_start or (lambda: True)
        self.sda = sda
        self.local_root = local_root

    def tick(self, now=None):
        now = now or repo.utcnow()
        with db.reading(self.bind) as session:
            if repo.site_list_expired(session, now):
                return      # held, unchecked, until the site list is current (7.4)
            waiting = [row.request_id for row in repo.unchecked_requests(session)]
        for request_id in waiting:
            if not self.can_start():
                return
            try:
                self._one(request_id, now)
            except (lslogin.Unavailable, rems_client.Unavailable, rems_client.RemsError,
                    ArchiveUnavailable) as failure:
                # LS Login, REMS or the archive is down, or REMS refused a call:
                # checked on the next tick.
                logger.warning("request %s waits: %s", request_id, type(failure).__name__)
                continue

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
        return request, version, key, applied, bindings

    def _one(self, request_id, now):
        request, version, key, applied, bindings = self._subject(request_id)
        visas, entitled, token = [], False, None
        inputs = Inputs(None)
        if version is not None and key is not None:
            try:
                token = self.vault.access_for(version.id, key.member, now)
            except tokens.NoToken:
                token = None
            if token is not None:
                visas = self.client.passport(token)
                values = [row.visa_value for row in bindings.values() if row is not None]
                entitled = self.rems is None or (applied and all(
                    value and self.rems.entitled(key.ls_aai_id, value) for value in values))
            if entitled and None not in bindings.values():
                inputs = self._listing(bindings, token)
        with db.writing(self.bind) as session:
            result = requests.check(session, self.keys, request_id, node=self.node,
                                    visas=Fetched(self.visa_check, visas, entitled),
                                    inputs=inputs, now=now)
        if result is not None and inputs.problem and result.outcome is Outcome.REFUSED:
            logger.warning("request %s: its inputs: %s", request_id, inputs.problem)
        if result is None or result.outcome is not Outcome.ACCEPTED:
            return
        workflow = result.payload["workflow"]
        version_id, member = version.id, key.member
        source = RequestInputs(self.sda, lambda: self.vault.access_for(
            version_id, member, valid_for=STAGING_MARGIN))
        try:
            run_id = self.start(request_id, workflow, inputs.matched,
                                {RequestInputs.name: source})
        except Exception:                            # noqa: BLE001
            logger.exception("request %s was accepted but its run did not start", request_id)
            return
        with db.writing(self.bind) as session:
            repo.link_run(session, request_id, run_id)

    def _listing(self, bindings, token):
        """The datasets' files for check 11. An outage is raised: the request waits."""
        try:
            return Inputs(self._files(bindings, token))
        except ArchiveUnavailable:
            raise
        except (DataSourceError, datasets.BindingError, OSError) as failure:
            return Inputs(None, problem=str(failure))

    def _files(self, bindings, token):
        files = {}
        for dataset_id, row in bindings.items():
            if row.type == datasets.SDA:
                if self.sda is None:
                    raise DataSourceError("sda bindings need BIOCHEF_SDA_URL")
                found = {f.name: (datasets.SDA, f) for f in self.sda.files(row.location, token)}
            else:
                folder = datasets.check_location(self.local_root, row.location)
                # Resolved under the folder, so a symlink cannot lead out of it.
                found = {name: (datasets.LOCALPATH,
                                datasource.resolve_under_root(folder, name))
                         for name in sorted(os.listdir(folder))
                         if os.path.isfile(os.path.join(folder, name))}
            clash = set(found) & set(files)
            if clash:
                raise DataSourceError(f"two datasets hold a file named {sorted(clash)[0]!r}")
            files.update(found)
        return files

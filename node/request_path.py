"""From a stored request to a run (SPEC.md, section 6.3 check 10, and 6.8).

For each request not checked yet, the tick:

1. renews the member's token (node/tokens.py), reads their Passport from LS Login
   and asks REMS, as the member, that they are still entitled to each dataset.
   All of it before any transaction, and the payload's own `visas` are ignored;
2. runs the eleven checks with what it fetched, and records the verdict;
3. for an accepted request, lists the inputs and starts the run in this process.

Inputs follow a convention until the payload maps them (coordinator follow-up):
each input node of the workflow takes the dataset file named after it (`reads`
takes `reads` or `reads.fastq`), and a workflow with one input over datasets with
one file takes that file. Folder bindings are read under BIOCHEF_LOCAL_ROOT and
`sda` bindings from the archive with the member's access token, which is held in
memory for the staging only: never in the environment, the workspace, the
manifest or a log.
"""

import logging
import os

import datasource
from datasource import DataSourceError
from node import datasets, lslogin, rems as rems_client, requests, tokens
from node.verify import Outcome
from store import db, repo

logger = logging.getLogger(__name__)


class Fetched:
    """Check 10 with the visas the node fetched itself, and REMS's entitlement."""

    def __init__(self, check, visas, entitled):
        self._check, self._visas, self._entitled = check, visas, entitled

    def allow(self, _carried, ls_aai_id, values, now):
        return self._entitled and self._check.allow(self._visas, ls_aai_id, values, now)


class RequestInputs(datasource.DataSource):
    """The source a request's run reads from: folder files and archive files."""

    name = "request"

    def __init__(self, sda=None, token=None):
        self._sda, self._token = sda, token

    def fetch(self, ws, name, spec):
        kind, item = spec
        if kind == datasets.SDA:
            self._sda.fetch(ws, name, item, self._token)
            return
        with open(item, "rb") as handle:
            ws.write_stream(name, handle)

    def drop_token(self):
        self._token = None


def _input_names(workflow):
    """Each input slot the workflow expects, with the id of its input node."""
    inputs = {node.get("id") for node in workflow.get("nodes", [])
              if node.get("type") == "inputWorkflowNode"}
    return {f"{edge['source']}-{edge['sourceHandle']}": edge["source"]
            for edge in workflow.get("edges", []) if edge.get("source") in inputs}


def match_inputs(workflow, files):
    """[(slot, spec)] for `files` ({name: spec}), by the convention above."""
    slots = _input_names(workflow)
    if len(slots) == 1 and len(files) == 1:
        return [(next(iter(slots)), next(iter(files.values())))]
    matched = []
    for slot, node_id in sorted(slots.items()):
        found = [spec for name, spec in files.items()
                 if name == node_id or name.split(".", 1)[0] == node_id]
        if len(found) != 1:
            raise DataSourceError(f"input {node_id!r}: {len(found)} dataset files are named "
                                  f"after it, and it needs exactly one")
        matched.append((slot, found[0]))
    return matched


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
            except (lslogin.Unavailable, rems_client.Unavailable, rems_client.RemsError) as failure:
                # LS Login or REMS is down or refused a call: checked on the next tick.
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
        return request, version, key, bindings

    def _one(self, request_id, now):
        request, version, key, bindings = self._subject(request_id)
        visas, entitled, token = [], False, None
        if version is not None and key is not None:
            try:
                token = self.vault.access_for(version.id, key.member, now)
            except tokens.NoToken:
                token = None
            if token is not None:
                visas = self.client.passport(token)
                values = [row.visa_value for row in bindings.values() if row is not None]
                entitled = self.rems is None or all(
                    value and self.rems.entitled(key.ls_aai_id, value) for value in values)
        with db.writing(self.bind) as session:
            result = requests.check(session, self.keys, request_id, node=self.node,
                                    visas=Fetched(self.visa_check, visas, entitled), now=now)
        if result is None or result.outcome is not Outcome.ACCEPTED:
            return
        workflow = result.payload["workflow"]
        source = RequestInputs(self.sda, token)
        try:
            files = self._files(bindings, token)
            inputs = [(RequestInputs.name, slot, spec)
                      for slot, spec in match_inputs(workflow, files)]
        except (DataSourceError, datasets.BindingError) as failure:
            logger.warning("request %s: its inputs could not be listed: %s",
                           request_id, failure)
            inputs = []
        try:
            run_id = self.start(request_id, workflow, inputs, {RequestInputs.name: source})
        except Exception:                            # noqa: BLE001
            logger.exception("request %s was accepted but its run did not start", request_id)
            return
        with db.writing(self.bind) as session:
            repo.link_run(session, request_id, run_id)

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

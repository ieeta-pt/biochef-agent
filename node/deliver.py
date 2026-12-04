"""Hand a node the documents the coordinator would relay, from files (tre-simulation).

    python -m node.deliver study FILE                  # a StudyVersion
    python -m node.deliver acceptance FILE             # {acceptance}
    python -m node.deliver workflow STUDY VERSION FILE # a Workflow
    python -m node.deliver request FILE                # {job_request, signature, payload,
                                                       #  sealed_token?}

Shapes are biochef-coordinator#9's, with #11's change: an acceptance carries no
token, and a request for a node that needs one has the member's access token,
sealed to this node, beside it (SPEC 6.8). Each document is checked and stored,
nothing more: the worker's tick files REMS applications and checks and runs
requests. Delivering the same document again changes nothing and says so;
different bytes under the same name (a study version, an acceptance's time, a
workflow's digest, a request_id) exit 1. No HTTP. This stands in for the coordinator client
until that exists.

FolderCoordinator is the other half: results go to BIOCHEF_COORDINATOR_OUTBOX_DIR
as files instead of to the coordinator.
"""

import argparse
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

from node import intake, keys as node_keys, requests
from node.decisions import canonical
from store import db, repo
from store.errors import StoreError


class FolderCoordinator:
    """egress.Coordinator that writes each partial to a folder, one file per request."""

    def __init__(self, folder):
        self.folder = Path(folder)
        if not self.folder.is_dir():
            raise ValueError(f"BIOCHEF_COORDINATOR_OUTBOX_DIR is not a folder: {folder}")

    @classmethod
    def from_settings(cls):
        folder = (os.getenv("BIOCHEF_COORDINATOR_OUTBOX_DIR") or "").strip()
        return cls(folder) if folder else None

    def post_result(self, partial):
        name = partial["statement"]["predicate"]["request_id"]
        if not isinstance(name, str) or not name or "/" in name or name.startswith("."):
            raise ValueError("a partial's request_id cannot name a file")
        # Written under a fresh name that mkstemp creates exclusively, so nothing
        # already in the outbox (a link planted under a guessable name) is opened or
        # followed. os.replace then swaps the directory entry, never a link's target.
        handle, temporary = tempfile.mkstemp(dir=self.folder, prefix=f".{name}.",
                                             suffix=".part")
        try:
            with os.fdopen(handle, "w") as out:
                out.write(json.dumps(partial, indent=2, sort_keys=True))
            os.replace(temporary, self.folder / f"{name}.json")
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise


def _canonical(path):
    """The document as RFC 8785 bytes: the form its signature covers, whatever the file's."""
    try:
        return canonical(json.loads(Path(path).read_bytes()))
    except (OSError, ValueError) as failure:
        raise intake.IntakeError(f"{path} is not a JSON document: {type(failure).__name__}")


def deliver(kind, args, *, bind, keys, node, now=None):
    """Store one document. Returns a short line saying what was stored."""
    with db.writing(bind) as session:
        if kind == "study":
            row = intake.receive_study(session, _canonical(args[0]), node=node, keys=keys,
                                       now=now)
            return f"study {row.study_id} v{row.version} {row.digest} {row.state}"
        if kind == "acceptance":
            document = json.loads(Path(args[0]).read_bytes())
            row = intake.receive_acceptance(session, canonical(document["acceptance"]),
                                            now=now)
            return ("acceptance older than the one held: ignored" if row is None
                    else f"acceptance by {row.member} at {row.at.isoformat()}")
        if kind == "workflow":
            study_id, version, path = args
            row = intake.receive_workflow(session, _canonical(path), study_id=study_id,
                                          version=int(version), now=now)
            return f"workflow {row.digest} {row.state}"
        if kind == "request":
            try:
                document = json.loads(Path(args[0]).read_bytes())
            except (OSError, ValueError) as failure:
                raise intake.IntakeError(
                    f"{args[0]} is not a JSON document: {type(failure).__name__}") from None
            raw, sealed = requests.split(document)
            request_id = json.loads(raw)["job_request"]["request_id"]
            held = repo.find_request(session, request_id) is not None
            # Other bytes under a request_id already held are a Conflict: exit 1.
            requests.receive(session, raw, now=now, sealed_token=sealed)
            with_token = ", with its sealed token," if sealed is not None else ","
            return (f"request {request_id} already stored" if held
                    else f"request {request_id} stored{with_token} checked on the next tick")
    raise ValueError(kind)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m node.deliver")
    parser.add_argument("kind", choices=["study", "acceptance", "workflow", "request"])
    parser.add_argument("args", nargs="+")
    options = parser.parse_args(argv)
    expected = 3 if options.kind == "workflow" else 1
    if len(options.args) != expected:
        parser.error(f"{options.kind} takes {expected} argument(s)")
    try:
        print(deliver(options.kind, options.args, bind=db.engine(), keys=node_keys.load(),
                      node=(os.getenv("BIOCHEF_NODE_NAME") or "").strip()))
    except (intake.IntakeError, requests.RequestError, StoreError, node_keys.NodeKeyError,
            KeyError, TypeError, ValueError) as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

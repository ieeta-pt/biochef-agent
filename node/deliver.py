"""Hand a node the documents the coordinator would relay, from files (tre-simulation).

    python -m node.deliver study FILE                  # a StudyVersion
    python -m node.deliver acceptance FILE             # {acceptance, sealed_token}
    python -m node.deliver workflow STUDY VERSION FILE # a Workflow
    python -m node.deliver request FILE                # {job_request, signature, payload}

Shapes are biochef-coordinator#9's. Each document is checked and stored, nothing
more: the worker's tick opens tokens, files REMS applications and checks and runs
requests. Delivering the same document again changes nothing; different bytes
under the same name exit 1. No HTTP. This stands in for the coordinator client
until that exists.

FolderCoordinator is the other half: results go to BIOCHEF_COORDINATOR_OUTBOX_DIR
as files instead of to the coordinator.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from node import intake, keys as node_keys, requests, tokens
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
        if not name or "/" in name or name.startswith("."):
            raise ValueError("a partial's request_id cannot name a file")
        path = self.folder / f"{name}.json"
        temporary = path.with_suffix(".part")
        temporary.write_text(json.dumps(partial, indent=2, sort_keys=True))
        os.replace(temporary, path)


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
            sealed = intake.sealed_from_base64(document["sealed_token"]["ciphertext"])
            row = intake.receive_acceptance(
                session, canonical(document["acceptance"]), sealed, node=node,
                vault=tokens.Vault(bind, keys, None), now=now)
            return ("acceptance older than the one held: ignored" if row is None
                    else f"acceptance by {row.member} at {row.at.isoformat()}")
        if kind == "workflow":
            study_id, version, path = args
            row = intake.receive_workflow(session, _canonical(path), study_id=study_id,
                                          version=int(version), now=now)
            return f"workflow {row.digest} {row.state}"
        if kind == "request":
            raw = _canonical(args[0])
            fields = json.loads(raw)["job_request"]
            if repo.find_request(session, fields["request_id"]) is None:
                requests.receive(session, raw, now=now)
            return f"request {fields['request_id']} stored, checked on the next tick"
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

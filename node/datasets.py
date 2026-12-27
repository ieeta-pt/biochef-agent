"""Where a dataset lives on this node (section 6.6).

A study names datasets by id, and a binding says which folder under
BIOCHEF_LOCAL_ROOT holds one. Bindings come from a config file, which is locked,
or from the page, which signs them. The config always wins: whoever runs the
machine has the last word on what is where.

A binding also carries the dataset's visa value, the exact string the data access
committee issues in a visa for it, usually a URL. A study's dataset id is this
node's own name for the data and visas do not use it, so the binding is what
connects the two. It decides who gets in, so it is signed with the location.

A binding names a folder, and a run reads files. `file_in_binding` is how one
reaches the other: a request names a file relative to the dataset, and this turns
that into the path LocalPathSource expects, refusing anything that climbs out of
the dataset's own folder. Staying under the root would not be enough, because the
root holds every other study's data too.
"""

import argparse
import hashlib
import logging
import os
import re
import sys
from typing import NamedTuple, Optional

import yaml

from datasource import DataSourceError, resolve_under_root
from node import data_types, decisions
from store import repo
from store.errors import Conflict
from store.states import Action, BindingSource, SubjectType

LOCALPATH = "localpath"
SDA = "sda"
"""A dataset in the GDI starter kit's archive: `location` is its dataset id there."""
CONFIG_USER = "config file"
"""Who a change made by the config file is recorded under. No person made it."""

DATASET_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
VISA_VALUE_LIMIT = 2048
TITLE_LIMIT = 200
DESCRIPTION_LIMIT = 2000
# What the site list takes. The hub checks the same when it builds the list.
DATA_TYPE_LIMIT = 64
REFERENCES = 8
REFERENCE_LIMIT = 64
CONDITIONS = 8
LABEL_LIMIT = 300
CODE_LIMIT = 64
SIZE_UNITS = ("people", "samples", "records", "files")
READ_LIMIT = 1 << 20
"""How much of each file `detect` reads."""
FILES_AT_START = 20
"""How many files of each dataset are read when the page starts, which waits for it."""
NOT_A_TYPE = (None, "LIST", "UNKNOWN")

logger = logging.getLogger(__name__)


class Entry(NamedTuple):
    """What a config file says about one dataset."""
    location: str
    visa_value: Optional[str] = None
    type: str = LOCALPATH


class BindingError(Exception):
    """A binding that cannot be accepted. The message is for the page."""


def check_location(root, location):
    """The folder a location means, or a refusal. Shared with LocalPathSource."""
    if not isinstance(location, str) or not location.strip():
        raise BindingError("A binding needs a folder under the data root.")
    if not root:
        raise BindingError("BIOCHEF_LOCAL_ROOT is not set, and it is the data root.")
    try:
        folder = resolve_under_root(root, location.strip())
    except DataSourceError:
        raise BindingError(f"{location!r} resolves outside the data root.") from None
    if not os.path.isdir(folder):
        raise BindingError(f"{location!r} is not a folder under the data root.")
    return folder


def check_visa_value(value):
    """The value to store, or None when there is none. Never rewritten.

    A visa is compared with this exactly, so a value is kept as it was issued. Only
    the space a form or a YAML file may add around it goes.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise BindingError("A visa value is text.")
    value = value.strip()
    if not value:
        return None
    if len(value) > VISA_VALUE_LIMIT:
        raise BindingError(f"A visa value has at most {VISA_VALUE_LIMIT} characters.")
    if not value.isprintable():
        raise BindingError("A visa value cannot hold control characters.")
    return value


def file_in_binding(root, location, relative):
    """A path for LocalPathSource: `relative`, inside this dataset's folder only."""
    folder = check_location(root, location)
    try:
        target = resolve_under_root(folder, relative)
    except DataSourceError:
        raise BindingError(f"{relative!r} is outside this dataset.") from None
    return os.path.relpath(target, os.path.realpath(root))


def _document(path):
    try:
        with open(path, "r") as handle:
            document = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as failure:
        raise BindingError(f"{path} cannot be read: {failure}") from None
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise BindingError(f"{path} must map dataset ids to bindings")
    return document


def load_file(path, root):
    """The bindings a config file declares: {dataset id: Entry}. Or a refusal."""
    entries = {}
    for dataset_id, entry in _document(path).items():
        if not isinstance(dataset_id, str) or not DATASET_ID.fullmatch(dataset_id):
            raise BindingError(f"{path}: {dataset_id!r} is not a dataset id")
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind not in (LOCALPATH, SDA):
            raise BindingError(f"{path}: {dataset_id} needs type: {LOCALPATH} or {SDA}")
        location = entry.get("location")
        try:
            if kind == SDA:
                if not isinstance(location, str) or not DATASET_ID.fullmatch(location.strip()):
                    raise BindingError("an sda location is the archive's dataset id")
            else:
                check_location(root, location)
            visa_value = check_visa_value(entry.get("visa_value"))
            described(entry)
        except BindingError as refused:
            raise BindingError(f"{path}: {dataset_id}: {refused}") from None
        entries[dataset_id] = Entry(location.strip(), visa_value, kind)
    return entries


def _public_text(value, name, limit):
    if not isinstance(value, str) or not value.strip():
        raise BindingError(f"the {name} is text")
    value = value.strip()
    if len(value) > limit or not value.isprintable():
        raise BindingError(f"the {name} is one line of at most {limit} characters")
    return value


def _power_of_ten(number):
    # bool is an int, and YAML reads 1e3 as text and 1000.0 as a float.
    return type(number) is int and number > 0 and str(number) == "1" + "0" * (len(str(number)) - 1)


def _size(size):
    if not isinstance(size, dict) or set(size) != {"unit", "from", "to"}:
        raise BindingError("the size has a unit, a from and a to, and nothing else")
    if size["unit"] not in SIZE_UNITS:
        raise BindingError(f"the size unit is one of {', '.join(SIZE_UNITS)}")
    low, high = size["from"], size["to"]
    if not (low == 0 and type(low) is int or _power_of_ten(low)) or not _power_of_ten(high):
        raise BindingError("the size runs between powers of ten, as from 100 to 1000")
    # From 0 to 1 says almost as much as an exact number.
    if high < 10 or high <= low:
        raise BindingError("the size to is at least 10, and larger than from")
    return {"unit": size["unit"], "from": low, "to": high}


def _condition(condition):
    if not isinstance(condition, dict) or "label" not in condition or set(condition) - {
            "label", "code"}:
        raise BindingError("the use conditions each have a label, and may have a code")
    kept = {"label": _public_text(condition["label"], "use condition label", LABEL_LIMIT)}
    if condition.get("code") is not None:
        kept["code"] = _public_text(condition["code"], "use condition code", CODE_LIMIT)
    return kept


def _listed(value, name, most):
    if not isinstance(value, list) or len(value) > most:
        raise BindingError(f"the {name} are a list of at most {most}")
    return value


def described(entry):
    """The public data_type, references, use_conditions and size of an entry, as
    the site list takes them, or a refusal that names the field."""
    kept = {}
    if entry.get("data_type") is not None:
        kept["data_type"] = _public_text(entry["data_type"], "data_type", DATA_TYPE_LIMIT)
    if entry.get("references") is not None:
        kept["references"] = [_public_text(reference, "reference", REFERENCE_LIMIT)
                              for reference in _listed(entry["references"], "references",
                                                       REFERENCES)]
    if entry.get("use_conditions") is not None:
        kept["use_conditions"] = [_condition(condition) for condition in _listed(
            entry["use_conditions"], "use_conditions", CONDITIONS)]
    if entry.get("size") is not None:
        kept["size"] = _size(entry["size"])
    return kept


def published(path, root):
    """What a config file says in public: ([{id, title, ...}], [other ids]).

    Only a dataset with a `title` is listed, because an id alone can already say too
    much. The location and the visa value are never in it.
    """
    document, listed, untitled = _document(path), [], []
    for dataset_id in load_file(path, root):
        entry = document[dataset_id]
        if entry.get("title") is None:
            untitled.append(dataset_id)
            continue
        try:
            public = {"id": dataset_id, "title": _public_text(entry["title"], "title",
                                                              TITLE_LIMIT)}
            if entry.get("description") is not None:
                public["description"] = _public_text(entry["description"], "description",
                                                     DESCRIPTION_LIMIT)
            public.update(described(entry))
        except BindingError as refused:
            raise BindingError(f"{path}: {dataset_id}: {refused}") from None
        listed.append(public)
    return listed, untitled


def binding_hash(location, visa_value, type):
    """What a decision about a binding signs, and what a checked request records.

    The type is in it: the same location means a folder for one type and an
    archive's dataset id for another, so a binding that changes type is another
    binding, and the decision signed for one does not vouch for the other. No
    default: a caller that leaves it out fails rather than signing localpath.
    """
    data = decisions.canonical({"type": type, "location": location,
                                "visa_value": visa_value})
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _describe(location, visa_value, type):
    return f"type {type}, location {location}, " + (
        f"visa value {visa_value}" if visa_value else "no visa value")


def _signed(session, keys, node, action, dataset_id, location, visa_value, type, user,
            now, reason=None):
    return decisions.decide(
        session, keys, node=node, subject_type=SubjectType.DATASET_BINDING,
        subject_id=dataset_id, subject_hash=binding_hash(location, visa_value, type),
        action=action,
        user=user, at=now, reason=reason or _describe(location, visa_value, type))


def _vouched_for(session, dataset_id, location, visa_value, type):
    """Whether the latest decision about the dataset binds exactly this."""
    latest = repo.decisions_about(session, SubjectType.DATASET_BINDING, dataset_id)
    return (bool(latest) and latest[0].action == Action.BIND.value
            and latest[0].subject_hash == binding_hash(location, visa_value, type))


def _plan(session, rows, entries):
    """What the file changes, as (what, dataset id, row, entry), before anything
    moves. A binding the file did not change is not in it."""
    plan = []
    for row in rows:
        if row.source == BindingSource.CONFIG.value and row.dataset_id not in entries:
            plan.append(("left", row.dataset_id, row, None))
    by_id = {row.dataset_id: row for row in rows}
    for dataset_id, entry in entries.items():
        row = by_id.get(dataset_id)
        wanted = (entry.location, entry.visa_value, entry.type)
        stored = row and (row.location, row.visa_value, row.type)
        if row is None:
            plan.append(("added", dataset_id, None, entry))
        elif row.source == BindingSource.PAGE.value:
            same = stored == wanted
            plan.append(("taken" if same else "replaced", dataset_id, row, entry))
        elif stored != wanted:
            plan.append(("changed", dataset_id, row, entry))
        elif not _vouched_for(session, dataset_id, *wanted):
            plan.append(("unvouched", dataset_id, row, entry))
    return plan


def sync(session, keys, node, entries, now=None):
    """Make the store match the config file. Returns the page bindings it replaced.

    Every change the file makes is signed under CONFIG_USER, as the page's are: a
    binding added, changed or taken over from the page is a bind, one that left
    the file is an unbind, each with the values in its reason. A binding the file
    did not change writes nothing. One stored before these decisions existed gets
    its bind once. A page binding the file covers with other values is unbound
    first, and the page reports each one.
    """
    now = now or repo.utcnow()
    rows = repo.dataset_bindings(session)
    plan = _plan(session, rows, entries)
    # Refused here, before anything has moved, rather than halfway (rule 6.2.10).
    kinds = {step[0] for step in plan}
    if kinds & {"left", "replaced"}:
        decisions.check(subject_type=SubjectType.DATASET_BINDING,
                        action=Action.UNBIND, user=CONFIG_USER)
    if kinds - {"left"}:
        decisions.check(subject_type=SubjectType.DATASET_BINDING,
                        action=Action.BIND, user=CONFIG_USER)
    replaced = []
    for what, dataset_id, row, entry in plan:
        if what == "left":
            _signed(session, keys, node, Action.UNBIND, dataset_id, row.location,
                    row.visa_value, row.type, CONFIG_USER, now,
                    "left the config file: was " + _describe(row.location,
                                                             row.visa_value, row.type))
            repo.drop_config_binding(session, dataset_id)
            continue
        if what == "replaced":
            replaced.append({"dataset_id": dataset_id,
                             "page": _describe(row.location, row.visa_value, row.type),
                             "config": _describe(entry.location, entry.visa_value,
                                                 entry.type),
                             "bound_by": row.bound_by})
            _signed(session, keys, node, Action.UNBIND, dataset_id, row.location,
                    row.visa_value, row.type, CONFIG_USER, now,
                    "the config file binds this dataset")
        now_is = _describe(entry.location, entry.visa_value, entry.type)
        if what in ("added", "replaced"):
            reason = "added by the config file: " + now_is
        elif what == "taken":
            reason = "taken over by the config file from the page: " + now_is
        elif what == "changed":
            reason = ("changed in the config file: was "
                      + _describe(row.location, row.visa_value, row.type)
                      + ", now " + now_is)
        else:
            reason = "in the config file, recorded now: " + now_is
        if what != "unvouched":
            repo.bind_dataset(session, dataset_id=dataset_id,
                              source=BindingSource.CONFIG, type=entry.type,
                              location=entry.location, visa_value=entry.visa_value,
                              bound_by=CONFIG_USER, now=now)
        _signed(session, keys, node, Action.BIND, dataset_id, entry.location,
                entry.visa_value, entry.type, CONFIG_USER, now, reason)
    session.flush()
    return replaced


def _named_by_a_study(session, dataset_id):
    return any(dataset_id in row.datasets for row in repo.open_versions(session))


def bind(session, keys, *, node, root, dataset_id, location, user, visa_value=None,
         now=None):
    """Bind or rebind from the page. Signed, audited, and never over the config."""
    decisions.check(subject_type=SubjectType.DATASET_BINDING, action=Action.BIND,
                    user=user)
    now = now or repo.utcnow()
    if not DATASET_ID.fullmatch(dataset_id or ""):
        raise BindingError("That is not a dataset id.")
    if not _named_by_a_study(session, dataset_id):
        raise BindingError(f"No pending or approved study names {dataset_id}.")
    check_location(root, location)
    location = location.strip()
    visa_value = check_visa_value(visa_value)
    row = repo.bind_dataset(session, dataset_id=dataset_id, source=BindingSource.PAGE,
                            type=LOCALPATH, location=location, visa_value=visa_value,
                            bound_by=user, now=now)
    _signed(session, keys, node, Action.BIND, dataset_id, location, visa_value,
            LOCALPATH, user, now)
    return row


def unbind(session, keys, *, node, dataset_id, user, now=None):
    decisions.check(subject_type=SubjectType.DATASET_BINDING, action=Action.UNBIND,
                    user=user)
    now = now or repo.utcnow()
    row = repo.dataset_binding(session, dataset_id)
    if row is None:
        raise Conflict(f"{dataset_id} is not bound.")
    location, visa_value, kind = row.location, row.visa_value, row.type
    repo.unbind_dataset(session, dataset_id)
    _signed(session, keys, node, Action.UNBIND, dataset_id, location, visa_value, kind,
            user, now)


# What type a dataset's files are, as the hub would say


def _text(data, cut):
    for end in range(len(data), max(len(data) - 4, -1), -1) if cut else (len(data),):
        try:
            return data[:end].decode("utf-8")
        except UnicodeDecodeError:
            continue    # a cut through a character, at the read limit
    return None


def detect_file(path):
    """The type of one file by its first READ_LIMIT bytes, or None. Reads nothing more."""
    with open(path, "rb") as handle:
        data = handle.read(READ_LIMIT + 1)
    cut, data = len(data) > READ_LIMIT, data[:READ_LIMIT]
    found = data_types.detect_binary_type(data)
    if found:
        return found
    text = _text(data, cut)
    if text is None:
        return None
    if not cut:
        found = data_types.detect_data_type(text)
        return None if found in NOT_A_TYPE else found
    # A FASTQ cut at a record that is not its fourth line reads as LIST, and the
    # same with the other formats whose records span lines.
    lines = text[:text.rfind("\n") + 1].splitlines(keepends=True)
    for dropped in range(4):
        found = data_types.detect_data_type("".join(lines[:len(lines) - dropped]))
        if found not in NOT_A_TYPE:
            return found
    return None


def detect_folder(folder, most=None):
    """[(file relative to the folder, its type or None)] of every file in it, or of
    the first `most`."""
    found = []
    for directory, folders, files in os.walk(folder):
        folders.sort()
        for name in sorted(files):
            if len(found) == most:
                return found
            relative = os.path.relpath(os.path.join(directory, name), folder)
            try:
                path = resolve_under_root(folder, relative)
            except DataSourceError:
                continue    # a link out of the dataset is not its data
            found.append((relative, detect_file(path) if os.path.isfile(path) else None))
    return found


def type_mismatches(path, root):
    """[(dataset id, the data_type written, the types its files show)] where the first
    files show types and the one written is not among them. Changes nothing."""
    document, mismatches = _document(path), []
    for dataset_id, entry in load_file(path, root).items():
        written = document[dataset_id].get("data_type")
        if entry.type != LOCALPATH or written is None:
            continue
        try:
            found = detect_folder(check_location(root, entry.location), FILES_AT_START)
        except OSError as unread:
            # It is only a warning: the page starts without it.
            logger.warning("%s could not be checked against its data_type: %s", dataset_id, unread)
            continue
        seen = sorted({kind for _, kind in found if kind})
        if seen and written.strip() not in seen:
            mismatches.append((dataset_id, written.strip(), seen))
    return mismatches


def warn_of_mismatches(path, root):
    """The mismatches, each also in the log, for the page to show."""
    mismatches = type_mismatches(path, root)
    for dataset_id, written, seen in mismatches:
        logger.warning("%s has data_type %s in %s, and its files look like %s. "
                       "Nothing was changed.", dataset_id, written, path, ", ".join(seen))
    return mismatches


def _detect(dataset_id, path, root, out):
    entries = load_file(path, root)
    if dataset_id not in entries:
        raise BindingError(f"{dataset_id} is not in {path}")
    entry = entries[dataset_id]
    if entry.type == SDA:
        print(f"{dataset_id} is in the archive, and the agent reads it only with a member's "
              f"token. Choose its data_type from the BioChef list of types.", file=out)
        return
    found = detect_folder(check_location(root, entry.location))
    if not found:
        print(f"{dataset_id} has no files.", file=out)
        return
    for relative, kind in found:
        print(f"{relative}: {kind or 'not recognized'}", file=out)
    kinds = {kind for _, kind in found}
    if len(kinds) == 1 and None not in kinds:
        print(f"\nEvery file is {kinds.pop()}. If that is what {dataset_id} is, add to it in "
              f"{path}:\n  data_type: {found[0][1]}", file=out)
    elif kinds == {None}:
        print(f"\nThe type of {dataset_id} was not recognized. Choose its data_type from the "
              f"BioChef list of types.", file=out)
    else:
        print(f"\nThe files of {dataset_id} are not all of one type. Choose its data_type from "
              f"the BioChef list of types.", file=out)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m node.datasets")
    commands = parser.add_subparsers(dest="command", required=True)
    detect = commands.add_parser(
        "detect", help="say what type the files of a dataset in the config file are")
    detect.add_argument("dataset_id")
    args = parser.parse_args(argv)
    path = (os.getenv("BIOCHEF_DATASET_BINDINGS_FILE") or "").strip()
    if not path:
        print("BIOCHEF_DATASET_BINDINGS_FILE is not set, and it lists the datasets",
              file=sys.stderr)
        return 1
    try:
        _detect(args.dataset_id, path, os.getenv("BIOCHEF_LOCAL_ROOT"), sys.stdout)
    except (BindingError, OSError) as refused:
        print(refused, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

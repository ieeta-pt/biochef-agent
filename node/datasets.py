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

import hashlib
import os
import re
from typing import NamedTuple, Optional

import yaml

from datasource import DataSourceError, resolve_under_root
from node import decisions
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


def published(path, root):
    """What a config file says in public: ([{id, title, description}], [other ids]).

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

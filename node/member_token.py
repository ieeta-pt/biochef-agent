"""BIOCHEF_MEMBER_TOKEN: whether this node needs a member's LS Login token (SPEC 6.8).

Where the node's data is decides it, so the node chooses, and the setting has no
default:

- `none`: the data is inside the TRE. The node receives no member token and keeps
  none; REMS decides whether a member may read.
- `request`: the data is in an archive that needs the member's token, read as soon
  as the request arrives. The node uses the access token sealed into each request
  for that run, and drops it.
- `own`: the same archive, with queues or reads that last longer than the token.
  The node exchanges the request's token for a refresh token of its own LS Login
  client, and keeps that.

The node publishes its mode in its document, and outside `none` the scope the
token needs, so the editor knows whether to seal a token for it and with what.
"""

import os

from node import lslogin

NONE = "none"
REQUEST = "request"
OWN = "own"
MODES = (NONE, REQUEST, OWN)

_SCOPES = {REQUEST: lslogin.REQUEST_SCOPE, OWN: lslogin.OWN_SCOPE}


def mode():
    """The node's mode, from BIOCHEF_MEMBER_TOKEN. Required: there is no default."""
    raw = (os.getenv("BIOCHEF_MEMBER_TOKEN") or "").strip()
    if raw not in MODES:
        raise ValueError("BIOCHEF_MEMBER_TOKEN must be none, request or own "
                         f"(where this node's data is decides it), not {raw!r}")
    return raw


def scope(chosen):
    """The scope a member's token needs on a node in this mode; None in `none`."""
    return _SCOPES.get(chosen)


def check(chosen, *, rems_url, client_id, secret_file, binding_types=(), issuer=None):
    """Refuse a node whose settings cannot work in this mode. Called at start.

    `none` relies on REMS alone, so it needs BIOCHEF_REMS_URL, and an `sda` binding
    there could never be read. `request` and `own` read the member's Passport from
    LS Login, so they need its issuer, and `own` the node's own LS Login client.
    `issuer` None skips that rule, for callers that only print the mode.
    """
    if chosen not in MODES:
        raise ValueError(f"unknown member token mode {chosen!r}")
    if chosen == NONE:
        if not rems_url:
            raise ValueError("BIOCHEF_MEMBER_TOKEN=none relies on REMS: "
                             "set BIOCHEF_REMS_URL")
        if "sda" in binding_types:
            raise ValueError("an sda binding reads the archive with the member's token, "
                             "which a node in none never has: use request or own")
    if chosen != NONE and issuer is not None and not issuer:
        raise ValueError(f"BIOCHEF_MEMBER_TOKEN={chosen} reads Passports from LS Login: "
                         "set BIOCHEF_LS_LOGIN_ISSUER")
    if chosen == OWN and not (client_id and secret_file):
        raise ValueError("BIOCHEF_MEMBER_TOKEN=own needs the node's own LS Login client: "
                         "BIOCHEF_LS_LOGIN_CLIENT_ID and "
                         "BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE")


def from_settings(binding_types=()):
    """The mode, checked against the rest of the node's settings."""
    chosen = mode()
    check(chosen, rems_url=(os.getenv("BIOCHEF_REMS_URL") or "").strip(),
          client_id=(os.getenv("BIOCHEF_LS_LOGIN_CLIENT_ID") or "").strip(),
          secret_file=(os.getenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE") or "").strip(),
          binding_types=binding_types,
          issuer=(os.getenv("BIOCHEF_LS_LOGIN_ISSUER") or "").strip())
    return chosen

"""The UI's settings, or a refusal to start.

The same rule as auth.py and audit.py: a half configured setting stops the
process, because each way of guessing here fails open. A page that starts
without a trail makes decisions nobody can account for, and one that starts
without knowing who may vouch for a user trusts everybody.

This process does not import convert.py, which is what loads .env for the API,
so it loads it itself.
"""

import ipaddress
import os
import re
import stat
from dataclasses import dataclass
from urllib.parse import urlsplit

from dotenv import load_dotenv

import audit
import runner

load_dotenv()

HEADER = "header"
DEV = "dev"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = "8081"
LOOPBACK_HOSTS = {"127.0.0.1", "::1"}

# sun_path is 108 bytes on Linux, the closing NUL included. Longer, and uvicorn
# fails at bind with a traceback instead of this module's one line.
MAX_SOCKET_PATH = 107

# RFC 9110 field-name. Anything else is not a header a proxy could set.
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


class SettingsError(Exception):
    """The UI cannot start like this."""


@dataclass(frozen=True)
class Settings:
    identity: str
    node_name: str
    host: str = DEFAULT_HOST
    port: int = int(DEFAULT_PORT)
    identity_header: str | None = None
    trusted_proxies: tuple = ()
    socket: str | None = None
    dev_user: str | None = None
    policy_engine_url: str | None = None
    required_visa: str | None = None
    local_root: str | None = None
    run_root: str | None = None
    bindings_file: str | None = None
    bindings_from_ui: bool = False
    egress_mode: str = "airlock"
    runner: str = "subprocess"
    signing_mode: str = "off"
    max_concurrent_runs: int = 4
    max_retained_runs: int = 32
    keep_outputs_seconds: int = 3600
    poll_seconds: int = 30
    network_isolated: bool = False
    guarantees: tuple = (("network", "none"), ("filesystem", "none"),
                         ("environment", "none"))
    require_network_isolation: bool = False
    # With REMS, the DAC's decision is read from the proposer's application.
    rems: bool = False
    # BIOCHEF_MEMBER_TOKEN, shown on the Node page; the node itself refuses to start without it.
    member_token: str | None = None
    # The file of the certificate the API process shows the coordinator. Its key is not read here.
    certificate: str | None = None

    @property
    def secure_cookies(self):
        # Dev is plain http on a loopback address, where a Secure cookie would
        # never come back. In header mode the browser only ever talks to the proxy.
        return self.identity == HEADER


def _setting(value):
    return (value or "").strip() or None


def _required(value, name, why):
    if value is None:
        raise SettingsError(f"{name} is required: {why}")
    return value


def _port(value):
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SettingsError(f"BIOCHEF_UI_PORT must be a port number, not {value!r}")
    return port


def _proxies(value):
    networks = []
    for item in value.split(","):
        try:
            network = ipaddress.ip_network(item.strip())
        except ValueError:
            raise SettingsError(f"BIOCHEF_UI_TRUSTED_PROXIES: {item.strip()!r} "
                                f"is not a CIDR with no host bits") from None
        if network.prefixlen == 0:
            # Trusting every address is the same as checking none of them.
            raise SettingsError(f"BIOCHEF_UI_TRUSTED_PROXIES: {network} trusts "
                                f"every address")
        networks.append(network)
    return tuple(networks)


def _socket(value):
    if not os.path.isabs(value):
        raise SettingsError(f"BIOCHEF_UI_SOCKET must be an absolute path, not {value!r}")
    if len(os.fsencode(value)) > MAX_SOCKET_PATH:
        raise SettingsError(f"BIOCHEF_UI_SOCKET: {value} is longer than the "
                            f"{MAX_SOCKET_PATH} bytes a unix socket path can have")
    directory = os.path.dirname(value)
    try:
        found = os.stat(directory)
    except OSError:
        found = None
    if found is None or not stat.S_ISDIR(found.st_mode):
        raise SettingsError(f"BIOCHEF_UI_SOCKET: {directory} is not a directory")
    # Its owner can change the mode below whenever they like.
    if found.st_uid != os.geteuid():
        raise SettingsError(f"BIOCHEF_UI_SOCKET: {directory} belongs to another "
                            f"user, who can open it to everyone. Make the user "
                            f"the page runs as its owner")
    # uvicorn makes the socket itself writable by everyone, so the directory is
    # the only thing that decides who may connect, and whoever does is the proxy.
    mode = stat.S_IMODE(found.st_mode)
    if mode & 0o007:
        raise SettingsError(f"BIOCHEF_UI_SOCKET: every user can enter {directory}, "
                            f"and whoever opens the socket can name any user. "
                            f"Make it 0750, with the proxy's group")
    # Write lets the group remove ui.sock and bind its own at the same path, and
    # then the proxy sends it every user's requests.
    if mode & 0o020:
        raise SettingsError(f"BIOCHEF_UI_SOCKET: the group can write in "
                            f"{directory}, so it can put its own socket in place "
                            f"of the page's. Make it 0750")
    return value


def _policy_engine(value):
    if value is None:
        return None
    # It ends up in an href, where `javascript:` would run in the page.
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise SettingsError("BIOCHEF_POLICY_ENGINE_URL must be an http or https URL")
    return value


def _flag(value, name):
    if value in (None, "false"):
        return False
    if value == "true":
        return True
    raise SettingsError(f"{name} must be true or false, not {value!r}")


def _bindings():
    """The dataset settings. Bindings need the source that can read them."""
    from_ui = _flag(_setting(os.getenv("BIOCHEF_DATASET_BINDINGS_FROM_UI")),
                    "BIOCHEF_DATASET_BINDINGS_FROM_UI")
    bindings_file = _setting(os.getenv("BIOCHEF_DATASET_BINDINGS_FILE"))
    root = _setting(os.getenv("BIOCHEF_LOCAL_ROOT"))
    if from_ui or bindings_file:
        sources = os.getenv("BIOCHEF_DATA_SOURCES") or ""
        if "localpath" not in [item.strip() for item in sources.split(",")]:
            raise SettingsError("dataset bindings need localpath in "
                                "BIOCHEF_DATA_SOURCES")
        if root is None or not os.path.isdir(root):
            raise SettingsError("dataset bindings need BIOCHEF_LOCAL_ROOT set to "
                                "an existing directory")
    return {"local_root": root, "bindings_file": bindings_file,
            "bindings_from_ui": from_ui}


def _whole(name, value):
    try:
        return int(value)
    except ValueError:
        raise SettingsError(f"{name} must be a whole number, not {value!r}") from None


def _positive(name, value):
    """A whole number of at least 1. A poll interval of 0 or less would show the
    coordinator offline right after every poll."""
    number = _whole(name, value)
    if number < 1:
        raise SettingsError(f"{name} must be at least 1, not {value!r}")
    return number


def _node_facts():
    """What the Node screen reports. The processes that use them still decide them."""
    return {
        "runner": _setting(os.getenv("BIOCHEF_RUNNER")) or "subprocess",
        "run_root": _setting(os.getenv("BIOCHEF_RUN_ROOT")),
        "signing_mode": (_setting(os.getenv("BIOCHEF_SIGNING_MODE")) or "off").lower(),
        "max_concurrent_runs": _whole(
            "BIOCHEF_MAX_CONCURRENT_RUNS",
            _setting(os.getenv("BIOCHEF_MAX_CONCURRENT_RUNS")) or "4"),
        "max_retained_runs": _whole(
            "BIOCHEF_MAX_RETAINED_RUNS",
            _setting(os.getenv("BIOCHEF_MAX_RETAINED_RUNS")) or "32"),
        "keep_outputs_seconds": _whole(
            "BIOCHEF_KEEP_OUTPUTS", _setting(os.getenv("BIOCHEF_KEEP_OUTPUTS")) or "3600"),
        "poll_seconds": _positive(
            "BIOCHEF_COORDINATOR_POLL_SECONDS",
            _setting(os.getenv("BIOCHEF_COORDINATOR_POLL_SECONDS")) or "30"),
    }


def _isolation(name):
    """What the runner guarantees, read from the runner, under the same rule."""
    try:
        chosen = runner.get_runner(name)
        required = runner.require_network_isolation()
    except ValueError as refused:
        raise SettingsError(str(refused)) from None
    return {"network_isolated": chosen.isolates_network,
            "guarantees": tuple(chosen.guarantees.items()),
            "require_network_isolation": required}


def _egress_mode():
    value = _setting(os.getenv("BIOCHEF_EGRESS_MODE"))
    if value not in ("airlock", "manual"):
        raise SettingsError("BIOCHEF_EGRESS_MODE must be `airlock` or `manual`; there "
                            "is no default, because each one lets results leave "
                            "differently")
    return value


def load():
    """The settings of this process, read from the environment."""
    mode = _setting(os.getenv("BIOCHEF_UI_IDENTITY"))
    if mode not in (HEADER, DEV):
        raise SettingsError("BIOCHEF_UI_IDENTITY must be `header` or `dev`; there "
                            "is no default, because each one trusts someone "
                            "different")
    if audit.path() is None:
        raise SettingsError("BIOCHEF_AUDIT_LOG is required: every decision made "
                            "on this page has to reach the audit trail")

    socket = _setting(os.getenv("BIOCHEF_UI_SOCKET"))
    if socket is not None:
        if mode == DEV:
            raise SettingsError("dev identity is for a browser on this machine, so "
                                "it has no BIOCHEF_UI_SOCKET")
        # The socket replaces the address, so a setting that names one would say
        # that someone else is trusted, or that the page listens where it does not.
        for name in ("BIOCHEF_UI_TRUSTED_PROXIES", "BIOCHEF_UI_HOST", "BIOCHEF_UI_PORT"):
            if _setting(os.getenv(name)) is not None:
                raise SettingsError(f"{name} does not apply with BIOCHEF_UI_SOCKET: "
                                    f"whoever can open the socket is the proxy")

    host = _setting(os.getenv("BIOCHEF_UI_HOST")) or DEFAULT_HOST
    fields = {
        "identity": mode,
        "host": host,
        "port": _port(_setting(os.getenv("BIOCHEF_UI_PORT")) or DEFAULT_PORT),
        "node_name": _required(_setting(os.getenv("BIOCHEF_NODE_NAME")),
                               "BIOCHEF_NODE_NAME", "it names this node"),
        "policy_engine_url": _policy_engine(
            _setting(os.getenv("BIOCHEF_POLICY_ENGINE_URL"))),
        "required_visa": _required(
            _setting(os.getenv("BIOCHEF_PASSPORT_REQUIRE_VISA")),
            "BIOCHEF_PASSPORT_REQUIRE_VISA",
            "every request is checked for a visa of that type"),
        "egress_mode": _egress_mode(),
        "rems": _setting(os.getenv("BIOCHEF_REMS_URL")) is not None,
        "member_token": _setting(os.getenv("BIOCHEF_MEMBER_TOKEN")),
        "certificate": _setting(os.getenv("BIOCHEF_COORDINATOR_CLIENT_CERT")),
        **_node_facts(),
        **_isolation(_setting(os.getenv("BIOCHEF_RUNNER")) or "subprocess"),
        **_bindings(),
    }

    if mode == HEADER:
        name = _required(_setting(os.getenv("BIOCHEF_UI_IDENTITY_HEADER")),
                         "BIOCHEF_UI_IDENTITY_HEADER",
                         "it carries the user name in header mode")
        if not HEADER_NAME.fullmatch(name):
            raise SettingsError(f"BIOCHEF_UI_IDENTITY_HEADER: {name!r} is not a "
                                f"header name")
        fields["identity_header"] = name
        if socket is not None:
            fields["socket"] = _socket(socket)
        else:
            proxies = _required(_setting(os.getenv("BIOCHEF_UI_TRUSTED_PROXIES")),
                                "BIOCHEF_UI_TRUSTED_PROXIES",
                                "it says who may set that header, unless "
                                "BIOCHEF_UI_SOCKET is set")
            fields["trusted_proxies"] = _proxies(proxies)
    else:
        if host not in LOOPBACK_HOSTS:
            raise SettingsError(f"dev identity gives every visitor the same name, "
                                f"so BIOCHEF_UI_HOST must be 127.0.0.1 or ::1, "
                                f"not {host}")
        fields["dev_user"] = _required(_setting(os.getenv("BIOCHEF_UI_DEV_USER")),
                                       "BIOCHEF_UI_DEV_USER",
                                       "dev identity needs a name to record")
    return Settings(**fields)

"""Named starting points for the settings that decide how exposed a run is (#17).

There are more settings than anyone sets correctly from scratch, and the ones
that matter most are the ones an operator is least likely to know exist. `BIOCHEF_RUNNER` defaults to running
every tool on the host as this service's user. `BIOCHEF_AUTH` defaults to
answering anybody. Neither default is wrong for a laptop and both are wrong for
a machine holding data, and nothing in a response says which you have.

A profile is a named set of DEFAULTS, not an override. Anything already in the
environment -- including anything from .env -- wins, because a configuration
system that silently discards what an operator explicitly set is worse than one
that makes them set more.

That does mean a profile can be quietly undone by a stray variable, which is why
`describe` exists and why startup prints it. "I selected the tre profile" and
"this service is configured the way tre describes" have to be the same sentence,
and the only way to know is to say what actually took effect.

Enforcement of the egress allowlist is NOT here. E4 says it can be an external
proxy or systemd at this stage, and pretending a Python dictionary constrains
outbound traffic would be the most dangerous kind of documentation. What the tre
profile does is state the allowlist so the thing enforcing it has something to
be checked against.
"""

import os
import shutil

import signing

DEV = "dev"
SERVER = "server"
TRE = "tre"

PROFILES = {
    # A laptop. Nothing here is a boundary, and the profile says so rather than
    # arriving at the same place by leaving everything unset.
    DEV: {
        "BIOCHEF_AUTH": "none",
        "BIOCHEF_RUNNER": "subprocess",
        "BIOCHEF_KEEP_WORKSPACE": "true",
        "REGISTRY_INSECURE": "true",
    },
    # Reachable by other people. Authentication on, tools in containers, a
    # run's directory removed when it finishes, and a bundle runs only with a
    # signature the policy accepts (#75). BIOCHEF_APPTAINER_ARGS is left to its
    # own default, --contain --cleanenv: setting it here would replace that
    # default rather than add to it, and drop --cleanenv.
    SERVER: {
        "BIOCHEF_AUTH": "bearer",
        "BIOCHEF_RUNNER": "apptainer",
        "BIOCHEF_KEEP_WORKSPACE": "false",
        "BIOCHEF_SIGNING_MODE": "strict",
        "REGISTRY_INSECURE": "false",
    },
    # A trusted research environment. Byte for byte the same as `server` today,
    # strict signing included, and that is worth stating rather than leaving to
    # be discovered: with the settings this service currently has there is
    # nothing further to tighten. What distinguishes a TRE is the egress
    # statement below, which nothing here enforces. When a setting exists that
    # does distinguish them -- a network policy, say -- this is where it goes,
    # and the test that tre is never weaker than server is what keeps that true.
    TRE: {
        "BIOCHEF_AUTH": "bearer",
        "BIOCHEF_RUNNER": "apptainer",
        "BIOCHEF_KEEP_WORKSPACE": "false",
        "BIOCHEF_SIGNING_MODE": "strict",
        "REGISTRY_INSECURE": "false",
    },
}

DEFAULT_REGISTRY = "registry.biochef.app"
"""REGISTRY_URL's default in convert.py; a test keeps the two the same."""


def egress(environ=None):
    """Where this build connects, from the settings that took effect.

    Stated, not enforced. Whatever does enforce it -- an egress proxy, a systemd
    unit, a network policy -- needs a list to be checked against, and a list that
    lives only in somebody's head is not one. It names only what this code
    contacts, read from the effective settings, because an operator copies it
    into a firewall: a name too many opens a hole for nothing, and one too few
    refuses every tool. A node adds the coordinator and the services its checks
    ask: LS Login, REMS and the archive.
    """
    environ = os.environ if environ is None else environ

    def setting(name):
        return (environ.get(name) or "").strip()

    found = [f"the OCI registry {setting('REGISTRY_URL') or DEFAULT_REGISTRY}, for "
             f"tool bundles and the signed catalog"]
    if setting("BIOCHEF_AUTH").lower() == "passport":
        issuer = setting("BIOCHEF_PASSPORT_ISSUER") or "(BIOCHEF_PASSPORT_ISSUER not set)"
        found.append(f"the passport issuer {issuer}, for its discovery document, "
                     f"keys and userinfo")
        for name in ("BIOCHEF_PASSPORT_JWKS_URL", "BIOCHEF_PASSPORT_USERINFO_URL"):
            if setting(name):
                found.append(f"{setting(name)}, as {name}")
        for visa_issuer in setting("BIOCHEF_PASSPORT_VISA_ISSUERS").split(","):
            if visa_issuer.strip():
                found.append(f"the visa issuer {visa_issuer.strip()}, for its "
                             f"discovery document and keys")
    node_services = (
        ("BIOCHEF_COORDINATOR_URL", "the coordinator {}, over mTLS, for its agent API"),
        ("BIOCHEF_LS_LOGIN_ISSUER", "LS Login {}, for its discovery document, keys, "
                                    "userinfo and token endpoint"),
        ("BIOCHEF_REMS_URL", "REMS {}, for members' applications and entitlements"),
        ("BIOCHEF_SDA_URL", "the archive {}, for sda datasets"),
    )
    for name, said in node_services:
        if setting(name):
            found.append(said.format(setting(name)))
    if setting("BIOCHEF_SIGNING_MODE").lower() in (signing.STRICT, signing.WARN):
        found.append("Sigstore, which cosign and slsa-verifier may reach for its trust "
                     "root and transparency log when they check a keyless signature")
    return found


class ProfileError(Exception):
    """The named profile does not exist."""


class Applied:
    """What a profile actually did, as opposed to what it describes."""

    def __init__(self, name, applied, overridden, environ=None):
        self.name = name
        self.applied = applied
        self.overridden = overridden
        # Kept so describe() can report what the configuration MEANS from what
        # actually took effect, rather than from what the profile asked for.
        self.environ = environ

    def __bool__(self):
        return True


def apply(environ=None):
    """Fill in a profile's defaults, leaving anything already set alone.

    Returns None when no profile was named, which is the historical behaviour
    and stays the default: adding this must not change what an existing
    deployment does.
    """
    environ = os.environ if environ is None else environ

    name = (environ.get("BIOCHEF_PROFILE") or "").strip().lower()
    if not name:
        return None
    if name not in PROFILES:
        raise ProfileError(
            f"BIOCHEF_PROFILE is {name!r}, which is not one of "
            f"{', '.join(sorted(PROFILES))}"
        )

    applied, overridden = [], []
    for key, value in sorted(PROFILES[name].items()):
        existing = environ.get(key)
        if existing is not None and existing != "":
            if existing != value:
                overridden.append((key, value, existing))
            continue
        environ[key] = value
        applied.append((key, value))
    return Applied(name, applied, overridden, environ)


# What a setting means, for the values where the meaning is the whole point. Read
# from the EFFECTIVE environment rather than from the profile, because the case
# worth catching is the one where they differ: a profile asking for bearer while
# something already set none has to report that this service answers anybody.
CONSEQUENCES = {
    ("BIOCHEF_AUTH", "none"):
        "this service will answer anybody who can reach it",
    ("BIOCHEF_RUNNER", "subprocess"):
        "tools run on the host as this service's user, with no container "
        "between them and the machine",
    ("REGISTRY_INSECURE", "true"):
        "registry traffic is plain HTTP",
    ("BIOCHEF_KEEP_WORKSPACE", "true"):
        "run directories are kept after a run finishes",
    ("BIOCHEF_REMS_ACCEPT_LICENSES", "true"):
        "REMS licenses are accepted in each member's name, terms they may never "
        "have seen",
    ("BIOCHEF_SDA_INSECURE_HTTP", "true"):
        "members' access tokens go to the archive in plain HTTP",
    ("BIOCHEF_MEMBER_TOKEN", "own"):
        "this node keeps a refresh token of its own for each member who sends it a "
        "request, until the study ends",
    ("BIOCHEF_MEMBER_TOKEN", "none"):
        "members send this node no token: REMS alone decides who reads its data",
}


def consequences(environ=None):
    """The effective configuration, said in terms of what it permits.

    The README's complaint about the defaults is that nothing tells an operator
    which service they are running. Printing BIOCHEF_AUTH=none does not fix
    that: it repeats the value they already typed. This says what it means.
    """
    environ = os.environ if environ is None else environ
    found = []
    for (key, value), meaning in sorted(CONSEQUENCES.items()):
        current = (environ.get(key) or "").strip().lower()
        if current == value:
            found.append(meaning)
    return found


# What verifying a bundle needs (signing.py, evidence_verification.py), as the
# setting that names each tool and its default.
SIGNING_TOOLS = (("BIOCHEF_COSIGN", "cosign"), ("BIOCHEF_SLSA_VERIFIER", "slsa-verifier"))


def signing_gaps(environ=None):
    """The signing mode in effect, and what it needs and does not have.

    Strict fails closed: with no cosign, no slsa-verifier or no usable policy,
    every tool is refused. That is the right failure and a surprising one, so
    the report says so at start rather than at the first run. Read from the
    effective environment, PATH included, so a test can give its own.
    """
    environ = os.environ if environ is None else environ
    mode = (environ.get("BIOCHEF_SIGNING_MODE") or "").strip().lower()
    if mode not in (signing.STRICT, signing.WARN):
        return mode, []
    missing = []
    for setting, default in SIGNING_TOOLS:
        binary = (environ.get(setting) or "").strip() or default
        if os.sep in binary:
            found = os.path.isfile(binary) and os.access(binary, os.X_OK)
        else:
            found = shutil.which(binary, path=environ.get("PATH", "")) is not None
        if not found:
            missing.append(f"{binary} cannot be found ({setting})")
    try:
        signing.load_policy((environ.get("BIOCHEF_SIGNING_POLICY") or "").strip())
    except signing.SignatureError as refused:
        missing.append(str(refused))
    return mode, missing


def _signing_lines(environ):
    mode, missing = signing_gaps(environ)
    if not missing:
        return []
    then = ("so every tool will be refused" if mode == signing.STRICT
            else "so every tool runs with a failed check reported")
    return ([f"  BIOCHEF_SIGNING_MODE={mode} is missing what it needs, {then}:"]
            + [f"    - {item}" for item in missing])


def describe(result):
    """What to print at startup.

    Every line an operator needs to tell "I asked for tre" apart from "this is
    what tre asks for". A profile that is mostly overridden is a normal thing to
    do and a dangerous thing to do by accident, so the overrides are listed
    rather than counted.
    """
    if result is None:
        lines = ["No profile selected; every setting is its own default."]
        lines += [f"  {meaning}" for meaning in consequences()]
        lines += _signing_lines(os.environ)
        return "\n".join(lines)

    lines = [f"Profile {result.name!r}:"]
    for key, value in result.applied:
        lines.append(f"  {key}={value}")
    for key, value, existing in result.overridden:
        lines.append(
            f"  {key}={existing}   (profile asks for {value}; "
            f"the environment already set this and wins)"
        )
    said = consequences(result.environ)
    if said:
        lines.append("  which means:")
        lines += [f"    - {meaning}" for meaning in said]
    lines += _signing_lines(result.environ)

    if result.name == TRE:
        lines.append("  egress is expected to be restricted to, from the settings "
                     "that took effect:")
        for entry in egress(result.environ):
            lines.append(f"    - {entry}")
        lines.append("  which this service states and does NOT enforce.")
    return "\n".join(lines)

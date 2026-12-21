"""Named profiles, and whether selecting one means anything (#17, E4).

Of all the settings, the two that decide how exposed a run is default to the
unguarded option: BIOCHEF_RUNNER runs tools on the host as this service's
user, and BIOCHEF_AUTH answers anybody. Neither default is wrong for a laptop.
Both are wrong for a machine holding data, and nothing in a response says which
one you are running.

The risk with a feature like this is that it becomes decoration: a profile that
sets a variable nothing reads, or one that an operator selects and which is then
quietly undone by a line in .env. Most of what follows is about those two.
"""

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import pytest

import profiles
from tests.test_signature_verification import POLICY


def _settings_the_code_reads():
    found = set()
    for module in REPO_ROOT.glob("*.py"):
        found |= set(re.findall(r'getenv\(\s*"([A-Z][A-Z0-9_]*)"',
                                module.read_text()))
    return found


def test_the_scan_finds_settings():
    """Guard against the assertion below passing over an empty set."""
    found = _settings_the_code_reads()
    assert len(found) >= 10
    assert "BIOCHEF_RUNNER" in found


def test_no_profile_sets_a_variable_nothing_reads():
    """The way this feature would rot.

    A profile listing BIOCHEF_ISOLATION_LEVEL would look like it hardened
    something and would do nothing at all, and nobody would find out, because
    the startup line would print it just the same.
    """
    read = _settings_the_code_reads()
    for name, settings in profiles.PROFILES.items():
        unknown = sorted(k for k in settings if k not in read)
        assert not unknown, f"profile {name!r} sets {unknown}, which nothing reads"


def test_every_profile_is_documented():
    readme = (REPO_ROOT / "README.md").read_text()
    for name in profiles.PROFILES:
        assert f"`{name}`" in readme, f"profile {name!r} is not in README.md"


def test_the_setting_that_selects_a_profile_is_itself_documented():
    """It escapes the guard that covers every other setting.

    test_settings_are_documented scans for `getenv("NAME")`, and this one is
    read as environ.get so that apply() can be given a dictionary. So the
    variable that turns the whole feature on is the one variable that scan does
    not cover, and renaming it would break nothing and be noticed by nobody.
    """
    for path in ("README.md", ".env.example"):
        text = (REPO_ROOT / path).read_text()
        assert "BIOCHEF_PROFILE" in text, f"BIOCHEF_PROFILE is absent from {path}"


def test_tre_is_never_weaker_than_server():
    """They are identical today, and the direction of any future difference.

    With the settings this service currently has there is nothing in tre left to
    tighten; what distinguishes it is an egress expectation nothing here
    enforces. That is worth pinning rather than leaving as an accident, because
    the tempting way to differentiate them later is to relax something in server.
    """
    server = profiles.PROFILES[profiles.SERVER]
    tre = profiles.PROFILES[profiles.TRE]
    for key, value in server.items():
        assert key in tre, f"tre drops {key}, which server sets"
        assert tre[key] == value, (
            f"tre sets {key}={tre[key]!r} where server sets {value!r}; if that "
            f"is deliberate, tre must be the stricter of the two"
        )


def test_the_report_says_what_the_configuration_means_not_what_was_typed():
    """The README's own complaint, applied to its own output.

    Printing BIOCHEF_AUTH=none repeats the value the operator typed. The thing
    they need to know is that it means this service answers anybody.
    """
    text = profiles.describe(profiles.apply({"BIOCHEF_PROFILE": "dev"}))
    assert "answer anybody" in text
    assert "on the host" in text


def test_the_meaning_is_read_from_what_took_effect_not_from_the_profile():
    """The case the whole feature exists for.

    A profile asking for bearer while something already set none must report
    that this service answers anybody -- reading the meaning off the profile's
    intent would print the exact opposite of the truth, next to the word `tre`.
    """
    text = profiles.describe(
        profiles.apply({"BIOCHEF_PROFILE": "tre", "BIOCHEF_AUTH": "none"})
    )
    assert "answer anybody" in text


@pytest.fixture
def verifiable(tmp_path):
    """What strict signing needs: cosign and slsa-verifier on PATH, and a policy."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("cosign", "slsa-verifier"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
        (tools / name).chmod(0o755)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(POLICY))
    return {"PATH": str(tools), "BIOCHEF_SIGNING_POLICY": str(policy)}


def test_a_hardened_profile_reports_no_consequences_to_warn_about(verifiable):
    text = profiles.describe(profiles.apply({"BIOCHEF_PROFILE": "tre", **verifiable}))
    assert "answer anybody" not in text
    assert "which means" not in text


def test_accepting_rems_licenses_for_members_is_reported(verifiable):
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_REMS_ACCEPT_LICENSES": "true", **verifiable}
    assert "terms they may never have seen" in profiles.describe(profiles.apply(environ))


def test_sending_tokens_to_the_archive_in_the_clear_is_reported(verifiable):
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_SDA_INSECURE_HTTP": "true", **verifiable}
    assert "plain HTTP" in profiles.describe(profiles.apply(environ))


@pytest.mark.parametrize(("mode", "said"), [
    ("own", "a refresh token of its own for each member"),
    ("none", "REMS alone decides who reads its data")])
def test_what_the_member_token_mode_keeps_is_reported(verifiable, mode, said):
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_MEMBER_TOKEN": mode, **verifiable}
    assert said in profiles.describe(profiles.apply(environ))


def test_a_node_in_request_has_nothing_to_report(verifiable):
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_MEMBER_TOKEN": "request", **verifiable}
    assert "which means" not in profiles.describe(profiles.apply(environ))


def test_a_nodes_coordinator_and_services_are_in_the_egress_list():
    listed = profiles.egress({"BIOCHEF_COORDINATOR_URL": "https://coordinator.test",
                              "BIOCHEF_LS_LOGIN_ISSUER": "https://login.test/oidc/",
                              "BIOCHEF_REMS_URL": "https://rems.test",
                              "BIOCHEF_SDA_URL": "https://download.test"})
    text = "\n".join(listed)
    for host in ("https://coordinator.test", "https://login.test/oidc/", "https://rems.test",
                 "https://download.test"):
        assert host in text
    assert "coordinator" not in "\n".join(profiles.egress({}))


def test_importing_convert_does_not_print():
    """A module that writes to stdout when imported interleaves with whatever
    its importer was saying. The catalogue converter imports this."""
    body = (REPO_ROOT / "convert.py").read_text()
    code = "\n".join(line.split("#", 1)[0] for line in body.splitlines())
    assert "profiles.apply(" in code, "convert no longer applies the profile"
    assert "profiles.describe(" not in code, (
        "convert prints the profile report at import time"
    )
    assert "profiles.describe(" in (REPO_ROOT / "main.py").read_text()


def test_no_profile_selected_changes_nothing():
    """Adding this must not change what an existing deployment does."""
    environ = {"BIOCHEF_RUNNER": "subprocess"}
    assert profiles.apply(environ) is None
    assert environ == {"BIOCHEF_RUNNER": "subprocess"}


def test_an_unknown_profile_refuses_to_start():
    """Rather than falling back to a default nobody chose."""
    with pytest.raises(profiles.ProfileError) as caught:
        profiles.apply({"BIOCHEF_PROFILE": "production"})
    assert "production" in str(caught.value)
    assert "dev" in str(caught.value), "the message should say what IS valid"


def test_a_profile_fills_in_what_is_unset():
    environ = {"BIOCHEF_PROFILE": "tre"}
    result = profiles.apply(environ)
    assert environ["BIOCHEF_AUTH"] == "bearer"
    assert environ["BIOCHEF_RUNNER"] == "apptainer"
    assert ("BIOCHEF_AUTH", "bearer") in result.applied
    assert not result.overridden


def test_the_environment_wins_over_the_profile():
    """A configuration system that discards what an operator set is worse than
    one that makes them set more."""
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_AUTH": "none"}
    result = profiles.apply(environ)
    assert environ["BIOCHEF_AUTH"] == "none"
    assert ("BIOCHEF_AUTH", "bearer", "none") in result.overridden


def test_an_override_is_reported_and_not_merely_counted():
    """The whole reason describe() exists.

    Selecting `tre` and having authentication off is a thing an operator may
    genuinely want and a thing they may do by accident, and the two are
    indistinguishable unless startup says which settings the profile did not get
    to decide.
    """
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_AUTH": "none"}
    text = profiles.describe(profiles.apply(environ))
    assert "BIOCHEF_AUTH=none" in text
    assert "bearer" in text
    assert "wins" in text


def test_an_empty_setting_is_treated_as_unset():
    """`BIOCHEF_AUTH=` in a .env file is not a choice of provider."""
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_AUTH": ""}
    profiles.apply(environ)
    assert environ["BIOCHEF_AUTH"] == "bearer"


def test_a_value_equal_to_the_profiles_own_is_not_reported_as_an_override():
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_AUTH": "bearer"}
    result = profiles.apply(environ)
    assert not result.overridden


def test_dev_is_the_unguarded_one_and_says_so():
    """Stated rather than reached by leaving everything unset.

    The difference matters: an operator reading the startup line should see that
    this service is answering anybody because a profile said so, not because
    nobody decided.
    """
    environ = {"BIOCHEF_PROFILE": "dev"}
    profiles.apply(environ)
    assert environ["BIOCHEF_AUTH"] == "none"
    assert environ["BIOCHEF_RUNNER"] == "subprocess"


def test_server_and_tre_both_authenticate_and_containerise():
    for name in (profiles.SERVER, profiles.TRE):
        settings = profiles.PROFILES[name]
        assert settings["BIOCHEF_AUTH"] == "bearer"
        assert settings["BIOCHEF_RUNNER"] == "apptainer"


@pytest.mark.parametrize("name", [profiles.SERVER, profiles.TRE])
def test_server_and_tre_run_only_signed_bundles(name):
    environ = {"BIOCHEF_PROFILE": name}
    profiles.apply(environ)
    assert environ["BIOCHEF_SIGNING_MODE"] == "strict"


def test_dev_leaves_signing_to_its_default():
    environ = {"BIOCHEF_PROFILE": "dev"}
    profiles.apply(environ)
    assert "BIOCHEF_SIGNING_MODE" not in environ


GAPS = ["cosign cannot be found (BIOCHEF_COSIGN)",
        "slsa-verifier cannot be found (BIOCHEF_SLSA_VERIFIER)",
        "BIOCHEF_SIGNING_POLICY is not set"]


@pytest.mark.parametrize("remove, named", zip(["cosign", "slsa-verifier", "policy"], GAPS))
def test_strict_says_what_it_is_missing_and_that_every_tool_will_be_refused(
        verifiable, remove, named):
    environ = {"BIOCHEF_PROFILE": "tre", **verifiable}
    if remove == "policy":
        del environ["BIOCHEF_SIGNING_POLICY"]
    else:
        (Path(environ["PATH"]) / remove).unlink()
    text = profiles.describe(profiles.apply(environ))
    assert "BIOCHEF_SIGNING_MODE=strict is missing what it needs, so every tool " \
           "will be refused:" in text
    assert named in text
    others = [gap for gap in GAPS if gap != named]
    assert not any(gap in text for gap in others), "only what is missing is named"


def test_a_policy_that_does_not_load_is_named_with_why(verifiable, tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{}")
    environ = {"BIOCHEF_PROFILE": "server", **verifiable,
               "BIOCHEF_SIGNING_POLICY": str(broken)}
    text = profiles.describe(profiles.apply(environ))
    assert "the signing policy is not biochef.signing-policy.v1" in text


def test_a_tool_named_by_its_path_must_be_that_file(verifiable, tmp_path):
    environ = {"BIOCHEF_PROFILE": "server", **verifiable,
               "BIOCHEF_COSIGN": str(tmp_path / "nowhere" / "cosign")}
    text = profiles.describe(profiles.apply(environ))
    assert f"{tmp_path / 'nowhere' / 'cosign'} cannot be found (BIOCHEF_COSIGN)" in text
    environ = {"BIOCHEF_PROFILE": "server", **verifiable,
               "BIOCHEF_COSIGN": str(Path(verifiable["PATH"]) / "cosign")}
    assert "missing what it needs" not in profiles.describe(profiles.apply(environ))


def test_warn_says_tools_run_with_the_failure_reported():
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_SIGNING_MODE": "warn"}
    text = profiles.describe(profiles.apply(environ))
    assert "BIOCHEF_SIGNING_MODE=warn is missing what it needs, so every tool runs " \
           "with a failed check reported:" in text


def test_signing_turned_off_has_nothing_to_miss():
    environ = {"BIOCHEF_PROFILE": "tre", "BIOCHEF_SIGNING_MODE": "off"}
    assert "missing what it needs" not in profiles.describe(profiles.apply(environ))


def test_without_a_profile_strict_still_says_what_it_is_missing(monkeypatch):
    monkeypatch.setenv("BIOCHEF_SIGNING_MODE", "strict")
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("BIOCHEF_SIGNING_POLICY", raising=False)
    text = profiles.describe(None)
    assert "every tool will be refused" in text and "cosign cannot be found" in text


@pytest.mark.parametrize("name", [profiles.SERVER, profiles.TRE])
def test_a_hardened_profile_keeps_the_container_flags_default(name):
    """The default is --contain --cleanenv. A profile value would replace it,
    so "--contain" alone dropped --cleanenv: every step inherited the Agent's
    environment, registry credentials included, under the profiles meant to be
    the safer ones."""
    environ = {"BIOCHEF_PROFILE": name}
    profiles.apply(environ)
    assert "BIOCHEF_APPTAINER_ARGS" not in environ


def test_tre_states_its_egress_allowlist_and_disclaims_enforcing_it():
    """E4 allows enforcement to be an external proxy at this stage.

    Which makes it important that the text does not read as though this service
    restricts anything. A dictionary in Python does not constrain outbound
    traffic, and documentation implying otherwise is the dangerous kind.
    """
    text = profiles.describe(profiles.apply({"BIOCHEF_PROFILE": "tre"}))
    assert "egress" in text
    assert "the OCI registry registry.biochef.app" in text
    assert "does NOT enforce" in text

    other = profiles.describe(profiles.apply({"BIOCHEF_PROFILE": "server"}))
    assert "egress" not in other, "only tre makes a claim about egress"


def _egress(**settings):
    environ = {"BIOCHEF_PROFILE": "tre", **settings}
    profiles.apply(environ)
    return profiles.egress(environ)


def test_the_egress_names_the_registry_that_is_configured():
    assert _egress(REGISTRY_URL="registry.tre.example")[0] == (
        "the OCI registry registry.tre.example, for tool bundles and the signed catalog")


def test_the_default_registry_is_the_one_convert_uses():
    source = (REPO_ROOT / "convert.py").read_text()
    assert f'os.getenv("REGISTRY_URL", "{profiles.DEFAULT_REGISTRY}")' in source


def test_bearer_auth_reaches_no_identity_provider():
    assert not any("issuer" in entry for entry in _egress())


def test_passport_auth_names_every_issuer_it_fetches_from():
    found = _egress(BIOCHEF_AUTH="passport",
                    BIOCHEF_PASSPORT_ISSUER="https://login.example/oidc/",
                    BIOCHEF_PASSPORT_JWKS_URL="https://keys.example/jwks",
                    BIOCHEF_PASSPORT_VISA_ISSUERS="https://rems.example/, https://dac.example/")
    text = "\n".join(found)
    assert "the passport issuer https://login.example/oidc/" in text
    assert "https://keys.example/jwks, as BIOCHEF_PASSPORT_JWKS_URL" in text
    assert "the visa issuer https://rems.example/" in text
    assert "the visa issuer https://dac.example/" in text
    assert "BIOCHEF_PASSPORT_USERINFO_URL" not in text, "only what is set"


@pytest.mark.parametrize("mode, reaches", [("strict", True), ("warn", True),
                                           ("off", False)])
def test_sigstore_is_named_only_when_signatures_are_checked(mode, reaches):
    found = _egress(BIOCHEF_SIGNING_MODE=mode)
    assert any(entry.startswith("Sigstore") for entry in found) is reaches


def test_the_tre_profile_names_sigstore_because_it_is_strict():
    assert any(entry.startswith("Sigstore") for entry in _egress())


def test_the_report_states_the_egress_of_the_settings_that_took_effect():
    text = profiles.describe(profiles.apply({"BIOCHEF_PROFILE": "tre",
                                             "REGISTRY_URL": "registry.tre.example"}))
    assert "the OCI registry registry.tre.example" in text
    assert "Sigstore" in text, "strict came from the profile, and the list knows it"


def test_describe_says_when_nothing_was_selected():
    assert "No profile" in profiles.describe(None)

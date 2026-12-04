"""node/rems.py against a stubbed REMS."""

import inspect
import json

import pytest

from node import rems
from tests.redirect_support import redirecting

URL = "https://rems.test"
ANA = "ana@example.org"
DIGEST = "sha256:" + "a" * 64


class FakeRems:
    """Answers like REMS 2.41 for one catalogue item, one form and one license."""

    def __init__(self, existing=None, state=rems.DRAFT, licenses=(1,)):
        self.calls = []
        self.existing = existing or []
        self.state = state
        self.licenses = licenses

    def application(self, app_id=7):
        return {"application/id": app_id, "application/state": self.state,
                "application/licenses": [{"license/id": i} for i in self.licenses],
                "application/forms": [{"form/id": 3, "form/fields": [
                    {"field/id": "biochef-study", "field/value": ""},
                    {"field/id": "biochef-study-json", "field/value": ""}]}]}

    def __call__(self, method, url, headers, data):
        path = url.removeprefix(URL + "/api")
        self.calls.append((method, path, headers["x-rems-user-id"], data))
        assert headers["x-rems-api-key"] == "KEY-SECRET"
        answers = {
            "/users/create": {"success": True},
            "/catalogue-items?resource=urn%3Ademo": [
                {"id": 11, "enabled": True, "archived": False}],
            "/my-applications": self.existing,
            "/applications/create": {"success": True, "application-id": 7},
            "/applications/7": self.application(),
            "/applications/add-attachment?application-id=7": {"success": True, "id": 5},
            "/applications/save-draft": {"success": True},
            "/applications/accept-licenses": {"success": True},
            "/applications/submit": {"success": True},
            "/entitlements?resource=urn%3Ademo&expired=false": [
                {"resource": "urn:demo", "user": {"userid": ANA}}],
        }
        if path not in answers:
            return 401, b'"Invalid anti-forgery token"'
        return 200, json.dumps(answers[path]).encode()


def client(fake, accept_licenses=False):
    return rems.Client(URL, "KEY-SECRET", "bot-biochef-agent",
                       accept_licenses=accept_licenses, send=fake)


def test_an_application_is_filed_in_the_members_name_with_the_study():
    fake = FakeRems()
    assert client(fake, accept_licenses=True).apply(ANA, ["urn:demo"], DIGEST, "st-01 v3", b'{"study": 1}') == 7
    paths = [path for _, path, _, _ in fake.calls]
    assert paths == ["/my-applications", "/catalogue-items?resource=urn%3Ademo",
                     "/applications/create", "/applications/add-attachment?application-id=7",
                     "/applications/7", "/applications/save-draft",
                     "/applications/accept-licenses", "/applications/submit"]
    acting = {path: user for _, path, user, _ in fake.calls}
    assert acting["/applications/submit"] == ANA
    assert acting["/catalogue-items?resource=urn%3Ademo"] == "bot-biochef-agent"
    draft = json.loads(next(data for _, path, _, data in fake.calls
                            if path == "/applications/save-draft"))
    assert draft["field-values"] == [
        {"form": 3, "field": "biochef-study", "value": f"{DIGEST}\nst-01 v3"},
        {"form": 3, "field": "biochef-study-json", "value": "5"}]
    attachment = next(data for _, path, _, data in fake.calls if "add-attachment" in path)
    assert b'{"study": 1}' in attachment
    accepted = json.loads(next(data for _, path, _, data in fake.calls
                               if path == "/applications/accept-licenses"))
    assert accepted == {"application-id": 7, "accepted-licenses": [1]}


def test_licenses_are_left_to_the_member_by_default():
    # Nobody showed the member these terms, so the node does not accept them in
    # their name: the application stays a draft they can finish in REMS.
    fake = FakeRems()
    assert client(fake).apply(ANA, ["urn:demo"], DIGEST, "st-01 v3", b"{}") == 7
    paths = [path for _, path, _, _ in fake.calls]
    assert paths[-1] == "/applications/save-draft"
    assert "/applications/accept-licenses" not in paths
    assert "/applications/submit" not in paths


def test_an_application_without_licenses_is_submitted_by_default():
    fake = FakeRems(licenses=())
    assert client(fake).apply(ANA, ["urn:demo"], DIGEST, "st-01 v3", b"{}") == 7
    paths = [path for _, path, _, _ in fake.calls]
    assert paths[-1] == "/applications/submit"
    assert "/applications/accept-licenses" not in paths


def overview(app_id, state, filename):
    """An entry of /my-applications: no form values, but the attachments' names."""
    return {"application/id": app_id, "application/state": state,
            "application/attachments": [{"attachment/id": 5, "attachment/filename": filename}]}


NAME = "study-sha256-" + "a" * 64 + ".txt"


def test_an_application_already_submitted_for_the_digest_is_reused():
    fake = FakeRems(existing=[overview(7, "application.state/submitted", NAME),
                              overview(6, "application.state/closed", "other.txt")])
    assert client(fake).apply(ANA, ["urn:demo"], DIGEST, "st-01 v3", b"{}") == 7
    assert [path for _, path, _, _ in fake.calls] == ["/my-applications"]


def test_a_draft_left_by_a_crash_is_finished_not_filed_again():
    fake = FakeRems(existing=[overview(7, rems.DRAFT, NAME)])
    assert client(fake, accept_licenses=True).apply(
        ANA, ["urn:demo"], DIGEST, "st-01 v3", b"{}") == 7
    paths = [path for _, path, _, _ in fake.calls]
    assert "/applications/create" not in paths and "/applications/submit" in paths


def test_entitlement_is_asked_as_the_member_and_must_name_them():
    fake = FakeRems()
    assert client(fake).entitled(ANA, "urn:demo")
    assert fake.calls[-1][2] == ANA
    assert not client(fake).entitled("bruno@example.org", "urn:demo")


def test_a_refused_call_is_an_error_without_the_key():
    with pytest.raises(rems.RemsError) as refused:
        client(FakeRems()).state(ANA, 99)
    assert "401" in str(refused.value) and "SECRET" not in str(refused.value)
    assert "SECRET" not in repr(client(FakeRems()))


def test_success_false_is_an_error():
    def send(method, url, headers, data):
        return 200, b'{"success": false, "errors": [{"type": "forbidden", "x": "ana"}]}'

    with pytest.raises(rems.RemsError, match="forbidden") as refused:
        client(send).ensure_user(ANA, "Ana", ANA)
    assert "ana" not in str(refused.value)


def test_an_outage_is_unavailable():
    def send(method, url, headers, data):
        raise OSError("down")

    with pytest.raises(rems.Unavailable):
        client(send).state(ANA, 7)


def test_nothing_here_can_approve():
    source = inspect.getsource(rems)
    for action in ("approve", "reject", "revoke", "close"):
        assert f"/applications/{action}" not in source


def test_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("BIOCHEF_REMS_URL", raising=False)
    assert rems.Client.from_settings() is None
    key = tmp_path / "key"
    key.write_text("KEY-SECRET\n")
    key.chmod(0o644)
    monkeypatch.setenv("BIOCHEF_REMS_URL", URL)
    monkeypatch.setenv("BIOCHEF_REMS_API_KEY_FILE", str(key))
    monkeypatch.setenv("BIOCHEF_REMS_BOT_USER", "bot-biochef-agent")
    with pytest.raises(ValueError, match="owner only"):
        rems.Client.from_settings()
    key.chmod(0o600)
    monkeypatch.delenv("BIOCHEF_REMS_ACCEPT_LICENSES", raising=False)
    assert rems.Client.from_settings().bot_user == "bot-biochef-agent"
    assert rems.Client.from_settings().accept_licenses is False
    monkeypatch.setenv("BIOCHEF_REMS_ACCEPT_LICENSES", "true")
    assert rems.Client.from_settings().accept_licenses is True
    monkeypatch.setenv("BIOCHEF_REMS_ACCEPT_LICENSES", "yes")
    with pytest.raises(ValueError, match="true or false"):
        rems.Client.from_settings()
    monkeypatch.delenv("BIOCHEF_REMS_ACCEPT_LICENSES")
    monkeypatch.setenv("BIOCHEF_REMS_URL", "http://rems.test")
    with pytest.raises(ValueError, match="https"):
        rems.Client.from_settings()


@pytest.mark.parametrize("state", ["application.state/rejected", "application.state/closed",
                                   "application.state/revoked"])
def test_the_dacs_no_is_final_for_the_digest(state):
    # Filing again would undo a close the DAC made on purpose (SPEC 6.8.3).
    fake = FakeRems(existing=[overview(7, state, NAME)])
    assert client(fake, accept_licenses=True).apply(
        ANA, ["urn:demo"], DIGEST, "st-01 v3", b"{}") == 7
    assert [path for _, path, _, _ in fake.calls] == ["/my-applications"]


@pytest.mark.parametrize("read", [
    lambda c: c.application(ANA, 7),
    lambda c: c.state(ANA, 7),
])
def test_an_application_is_read_as_the_member_never_as_the_bot(read):
    # Check 10 takes the member's own application: the bot would see anyone's.
    fake = FakeRems()
    read(client(fake))
    assert [(path, user) for _, path, user, _ in fake.calls] == [("/applications/7", ANA)]


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_server_error_is_unavailable_not_a_refusal(status):
    def send(method, url, headers, data):
        return status, b'{"success": false, "errors": [{"type": "t"}]}'

    with pytest.raises(rems.Unavailable, match=str(status)):
        client(send).state(ANA, 7)


@pytest.mark.parametrize("content", ["", "\n", "  \n\n"])
def test_an_empty_key_file_is_refused(tmp_path, content):
    key = tmp_path / "key"
    key.write_text(content)
    key.chmod(0o600)
    with pytest.raises(ValueError, match="empty"):
        rems._read_key(str(key))


def test_a_redirect_is_not_followed_with_the_key():
    with redirecting() as (url, reached):
        status, _ = client(FakeRems())._urlopen(
            "GET", url, {"x-rems-api-key": "KEY-SECRET", "x-rems-user-id": ANA}, None)
    assert status == 302 and reached == []

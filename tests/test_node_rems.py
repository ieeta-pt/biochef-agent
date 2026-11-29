"""node/rems.py against a stubbed REMS."""

import inspect
import json

import pytest

from node import rems

URL = "https://rems.test"
ANA = "ana@example.org"
DIGEST = "sha256:" + "a" * 64


class FakeRems:
    """Answers like REMS 2.41 for one catalogue item, one form and one license."""

    def __init__(self, existing=None, state=rems.DRAFT):
        self.calls = []
        self.existing = existing or []
        self.state = state

    def application(self, app_id=7):
        return {"application/id": app_id, "application/state": self.state,
                "application/licenses": [{"license/id": 1}],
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


def client(fake):
    return rems.Client(URL, "KEY-SECRET", "bot-biochef-agent", send=fake)


def test_an_application_is_filed_in_the_members_name_with_the_study():
    fake = FakeRems()
    assert client(fake).apply(ANA, ["urn:demo"], DIGEST, "st-01 v3", b'{"study": 1}') == 7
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
    assert client(fake).apply(ANA, ["urn:demo"], DIGEST, "st-01 v3", b"{}") == 7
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
    assert rems.Client.from_settings().bot_user == "bot-biochef-agent"
    monkeypatch.setenv("BIOCHEF_REMS_URL", "http://rems.test")
    with pytest.raises(ValueError, match="https"):
        rems.Client.from_settings()

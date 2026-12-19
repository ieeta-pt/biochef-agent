"""REMS as a node uses it: apply in a member's name, read the decision, check entitlements.

The node's API key belongs to a bot user with the user-owner role, so that it can
create each member's REMS user. That role also lets it change users. Its
`api-key allow` list covers applying, reading and creating users, and nothing that
approves or closes: the DAC decides in REMS. Every call names the user it acts as,
so an application is the member's own, and is read as the member.

One application per member per study version, found again by its attachment's
name. Once it is submitted, the DAC's answer is final for that version: a
rejected, closed or revoked application is never filed again, or the node would
undo the DAC's close (SPEC 6.8.3). A fix the DAC wants before deciding is a
"return" in REMS, which the member answers there. The way back from a "no" is a
new study version, which gets a new application.

The REMS form needs a text field `biochef-study` (the study digest, then a note
for the DAC: the study, when it ends, and the member's older applications still
open, which the DAC closes) and an attachment field `biochef-study-json` (the
signed study, as .txt).

Licenses: a member is bound only by terms they saw. An acceptance will name the
licenses it accepts once the editor shows them; until then the node accepts none
in a member's name and leaves an application with licenses as a draft, which the
member can finish in REMS. BIOCHEF_REMS_ACCEPT_LICENSES=true accepts them all, for
test setups only.
"""

import json
import os
import secrets
import stat
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 20
STUDY_FIELD = "biochef-study"
STUDY_FILE_FIELD = "biochef-study-json"
APPROVED = "application.state/approved"
REVOKED = "application.state/revoked"
DRAFT = "application.state/draft"


class RemsError(Exception):
    """REMS refused a call or answered with success false."""


class Unavailable(Exception):
    """REMS could not be reached. Try again later."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _accept_licenses():
    raw = (os.getenv("BIOCHEF_REMS_ACCEPT_LICENSES") or "false").strip().lower()
    if raw not in ("true", "false"):
        raise ValueError(f"BIOCHEF_REMS_ACCEPT_LICENSES must be true or false: {raw!r}")
    return raw == "true"


def _read_key(path):
    if not path:
        raise ValueError("BIOCHEF_REMS_API_KEY_FILE is required with BIOCHEF_REMS_URL")
    if os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError(f"{path} must be readable by its owner only")
    with open(path) as handle:
        key = handle.read().strip()
    if not key:
        raise ValueError(f"{path} is empty")
    return key


class Client:
    """One REMS, through the node's bot key."""

    def __init__(self, url, api_key, bot_user, *, accept_licenses=False, send=None):
        if not url or not url.startswith("https://"):
            raise ValueError(f"BIOCHEF_REMS_URL must be https: {url!r}")
        if not bot_user:
            raise ValueError("BIOCHEF_REMS_BOT_USER is required with BIOCHEF_REMS_URL")
        self.url = url.rstrip("/")
        self.bot_user = bot_user
        self._key = api_key
        self.accept_licenses = accept_licenses
        self._send = send or self._urlopen

    @classmethod
    def from_settings(cls):
        """None when BIOCHEF_REMS_URL is unset: the node then runs without REMS."""
        url = (os.getenv("BIOCHEF_REMS_URL") or "").strip()
        if not url:
            return None
        return cls(url, _read_key((os.getenv("BIOCHEF_REMS_API_KEY_FILE") or "").strip()),
                   (os.getenv("BIOCHEF_REMS_BOT_USER") or "").strip(),
                   accept_licenses=_accept_licenses())

    def __repr__(self):
        return (f"rems.Client({self.url!r}, bot_user={self.bot_user!r}, "
                f"accept_licenses={self.accept_licenses})")

    def _urlopen(self, method, url, headers, data):
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def _call(self, method, path, user, body=None, raw=None, content_type="application/json"):
        headers = {"x-rems-api-key": self._key, "x-rems-user-id": user,
                   "accept": "application/json"}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            headers["content-type"] = content_type
        try:
            status, payload = self._send(method, f"{self.url}/api{path}", headers, data)
        except OSError as failure:
            raise Unavailable(f"REMS {method} {path.split('?')[0]}: "
                              f"{type(failure).__name__}") from None
        if status >= 500:
            raise Unavailable(f"REMS {method} {path.split('?')[0]}: {status}")
        try:
            answer = json.loads(payload) if payload.strip() else None
        except ValueError:
            answer = None
        if status != 200 or (isinstance(answer, dict) and answer.get("success") is False):
            # A refused path answers 401 "Invalid anti-forgery token". Only types
            # leave REMS's errors, never values.
            kinds = [e.get("type") for e in (answer or {}).get("errors", [])
                     if isinstance(e, dict)] if isinstance(answer, dict) else []
            raise RemsError(f"REMS {method} {path.split('?')[0]}: {status} {kinds}")
        return answer

    def ensure_user(self, sub, name, email):
        """Create or update the member's REMS user, as the bot (role user-owner)."""
        self._call("POST", "/users/create", self.bot_user,
                   {"userid": sub, "name": name or sub, "email": email})

    def catalogue_items(self, resids):
        """The enabled catalogue item id of each resource; RemsError if one has none."""
        found = []
        for resid in resids:
            query = urllib.parse.urlencode({"resource": resid})
            items = [item for item in self._call("GET", f"/catalogue-items?{query}",
                                                 self.bot_user) or []
                     if item.get("enabled") and not item.get("archived")]
            if not items:
                raise RemsError(f"REMS has no enabled catalogue item for {resid}")
            found.append(items[0]["id"])
        return found

    def apply(self, sub, resids, study_digest, summary, study_bytes):
        """The member's application for these resources, filed and submitted once per digest.

        Returns its id. The study is attached under a name made from its digest,
        which is how an application already filed for it is found again. One with
        licenses stays a draft unless this node may accept them (module docstring).
        One already submitted is returned as it is, whatever its state: a rejected,
        closed or revoked one stays the answer for this digest.
        """
        name = "study-" + study_digest.replace(":", "-") + ".txt"
        found = self._existing(sub, name)
        if found is None:
            items = self.catalogue_items(resids)
            app_id = self._call("POST", "/applications/create", sub,
                                {"catalogue-item-ids": items})["application-id"]
            attachment = self._attach(sub, app_id, name, study_bytes)
        elif found["application/state"] != DRAFT:
            return found["application/id"]
        else:
            app_id, attachment = found["application/id"], found["attachment"]
        application = self.application(sub, app_id)
        form = self._form(application)
        self._call("POST", "/applications/save-draft", sub, {
            "application-id": app_id,
            "field-values": [
                {"form": form, "field": STUDY_FIELD, "value": f"{study_digest}\n{summary}"},
                {"form": form, "field": STUDY_FILE_FIELD, "value": str(attachment)}]})
        licenses = [lic["license/id"] for lic in application.get("application/licenses", [])]
        if licenses:
            if not self.accept_licenses:
                return app_id   # a draft: the member accepts the licenses in REMS
            self._call("POST", "/applications/accept-licenses", sub,
                       {"application-id": app_id, "accepted-licenses": licenses})
        self._call("POST", "/applications/submit", sub, {"application-id": app_id})
        return app_id

    def _existing(self, sub, name):
        """The member's newest application carrying the study, with its attachment id."""
        for application in sorted(self._call("GET", "/my-applications", sub) or [],
                                  key=lambda a: a.get("application/id", 0), reverse=True):
            for attachment in application.get("application/attachments", []):
                if attachment.get("attachment/filename") == name:
                    return application | {"attachment": attachment["attachment/id"]}
        return None

    def _form(self, application):
        for form in application.get("application/forms", []):
            ids = {field.get("field/id") for field in form.get("form/fields", [])}
            if {STUDY_FIELD, STUDY_FILE_FIELD} <= ids:
                return form["form/id"]
        raise RemsError(f"the REMS form has no {STUDY_FIELD} and {STUDY_FILE_FIELD} fields")

    def _attach(self, sub, app_id, name, study_bytes):
        # REMS takes attachments by file extension, and .json is not one it allows.
        boundary = secrets.token_hex(16)
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{name}\"\r\nContent-Type: text/plain\r\n\r\n").encode()
        body += study_bytes + f"\r\n--{boundary}--\r\n".encode()
        answer = self._call("POST", f"/applications/add-attachment?application-id={app_id}",
                            sub, raw=body,
                            content_type=f"multipart/form-data; boundary={boundary}")
        return answer["id"]

    def application(self, sub, app_id):
        """The application as its applicant sees it."""
        return self._call("GET", f"/applications/{int(app_id)}", sub)

    def state(self, sub, app_id):
        """For example application.state/submitted or application.state/approved."""
        return self.application(sub, app_id)["application/state"]

    def entitled(self, sub, resid):
        """Whether the member holds an active entitlement to the resource now.

        Asked as the member: REMS answers a plain user about themselves only,
        whatever ?user= says.
        """
        query = urllib.parse.urlencode({"resource": resid, "expired": "false"})
        return any(entry.get("resource") == resid
                   and (entry.get("user") or {}).get("userid") == sub
                   for entry in self._call("GET", f"/entitlements?{query}", sub) or [])

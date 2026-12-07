"""Which browser origins may call this service (#74).

The editor runs on one origin and the agent on another, so a call from the page
is cross-origin, and without CORS headers the browser withholds the response.
For `POST /convert` that is worse than a refusal: multipart is a safelisted
content type, so there is no preflight, the agent runs the whole workflow, and
only the answer is lost.

Closed by default. An empty setting adds no CORS headers at all, which is what
this service did before. Origins are exact, and `*` is refused: this service
executes tool binaries, and which pages may drive it is a decision a deployment
makes by name, not one it inherits from a wildcard.
"""

import os
import re

ORIGIN = re.compile(r"\Ahttps?://[a-z0-9.-]+(:([0-9]{1,5}))?\Z")
"""scheme://host[:port] and nothing else, in lower case.

A browser sends `Origin` with no path and no trailing slash, and with the host
in lower case, so a configured `http://localhost:3000/` or
`http://LocalHost:3000` would never match and the deployment would look
configured while refusing every call. Refused at startup instead, as is a port
no browser can send.
"""


def get_cors_origins(value=None):
    """The configured origins, or [] when none are -- refusing to start on a bad one."""
    raw = os.getenv("BIOCHEF_CORS_ORIGINS", "") if value is None else value
    origins = [part.strip() for part in raw.split(",") if part.strip()]
    for origin in origins:
        if origin == "*":
            raise ValueError(
                "BIOCHEF_CORS_ORIGINS does not accept '*'. Name the origins "
                "that may call this service, e.g. http://localhost:3000."
            )
        match = ORIGIN.match(origin)
        if not match or int(match.group(2) or 0) > 65535:
            raise ValueError(
                f"BIOCHEF_CORS_ORIGINS entry {origin!r} is not an origin. "
                f"Use scheme://host[:port] in lower case, with no path or trailing "
                f"slash, exactly as a browser sends it."
            )
    return origins


def middleware_options(origins):
    """What CORSMiddleware is given. One place, so main and its tests agree."""
    return dict(
        allow_origins=origins,
        allow_methods=["GET", "HEAD", "POST"],
        # X-Request-Id both ways, so a page can number its requests and read the
        # number of any answer, a refusal included (requestid.py).
        # Idempotency-Key so a page can retry a submission it lost the answer to
        # without running the work twice (idempotency.py).
        allow_headers=["Authorization", "Content-Type", "X-Request-Id", "Idempotency-Key"],
        # Retry-After rides on the 503 at capacity; a page needs it to back off.
        expose_headers=["Retry-After", "X-Request-Id"],
        # Bearer travels in a header, not a cookie, so credentials mode is not
        # needed -- and leaving it off keeps cookies out of it entirely.
        allow_credentials=False,
    )

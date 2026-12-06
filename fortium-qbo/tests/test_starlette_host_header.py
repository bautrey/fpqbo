"""The installed Starlette must not let a Host header rewrite request.url.path.

CVE-2026-48710 (GHSA-86qp-5c8j-p5mr, CISA KEV): Starlette before 1.0.1 rebuilt
``request.url`` by concatenating ``http://{host}{path}`` and re-parsing it, so a
Host of ``example.com/abc?bar=`` turned a request for ``/foo`` into a
``request.url.path`` of ``/abc`` while routing still ran ``/foo``. Any check
keyed on ``request.url.path`` could be walked around.

fpqbo pins Starlette exactly (requirements.in). This guards CVE-2026-48710 only:
moving the pin below 1.0.1 turns it red. The four later advisories the 1.10.0
pin also clears (fixed by 1.3.1) have no test here, so the pin comment in
requirements.in is what holds the floor at 1.3.1.
"""

from starlette.requests import Request


def _request(host: bytes, path: str) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", host)],
    }
    return Request(scope)


def test_a_malformed_host_cannot_change_the_path_the_app_sees():
    request = _request(b"example.com/abc?bar=", "/api/accounts/")
    assert request.url.path == "/api/accounts/"


def test_a_well_formed_host_is_still_used():
    request = _request(b"qbo-oauth.onrender.com", "/api/accounts/")
    assert request.url.hostname == "qbo-oauth.onrender.com"
    assert request.url.path == "/api/accounts/"

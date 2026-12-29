"""Offline tests: pytest -q (no network access and no browser required)."""

import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from platefinder_fullunblock import (
    CACHE_DAYS,
    DMV,
    SiteProblem,
    TransactionError,
    classify_response,
    load_recent,
    problem_with,
    save,
)

CHALLENGE = (
    "<noscript>Please enable JavaScript to view the page content."
    "<br/>Your support ID is: 4665803981487873028.</noscript>"
)


@pytest.mark.parametrize("plate", ["GO 4 IT", "NY", "ABCDEFGH", "QXZ@7KVW", "ABC123"])
def test_allowed(plate):
    assert problem_with(plate, "passenger") is None


@pytest.mark.parametrize(
    "plate", ["A", "ABCDEFGHI", "JOE-1", "@JOE", "JOE@", "A@B@C", "ABC1234", "12345AB"]
)
def test_not_allowed(plate):
    assert problem_with(plate, "passenger")


def test_motorcycle_rules():
    assert problem_with("ABCDEF", "motorcycle") is None
    assert problem_with("ABCDEFG", "motorcycle")
    assert problem_with("AB@CD", "motorcycle")


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("emppasplatedisplay.cfm", "available"),
        ("empcomplatedisplay.cfm", "available"),
        ("empmotplatedisplay.cfm", "available"),
        ("/platespersonalized/empplatenotavail.cfm", "unavailable"),
        ("empplatenotavail.cfm?plate=TAKEN", "unavailable"),
        (
            "https://transact3.dmv.ny.gov/platespersonalized/emppasplatedisplay.cfm",
            "available",
        ),
    ],
)
def test_verdict_is_read_from_the_redirect(location, expected):
    assert classify_response(302, location, b"") == expected


@pytest.mark.parametrize(
    ("status", "location", "body"),
    [
        (302, "index.cfm#cf-transaction-error", b""),
        (302, "index.cfm", b""),
        (200, None, b"<html>TRANSACTION ERROR (CF)</html>"),
    ],
)
def test_transaction_errors_are_not_verdicts(status, location, body):
    with pytest.raises(TransactionError):
        classify_response(status, location, body)


def test_stops_when_challenged():
    with pytest.raises(SiteProblem, match="bot protection"):
        classify_response(200, None, CHALLENGE.encode())


@pytest.mark.parametrize(
    ("status", "location", "body"),
    [
        (200, None, b"<html>Generic Error</html>"),
        (302, "somewhereelse.cfm", b""),
        (500, None, b""),
    ],
)
def test_unexpected_responses_are_never_a_result(status, location, body):
    with pytest.raises(SiteProblem):
        classify_response(status, location, body)


def test_cache_round_trip(tmp_path):
    path = tmp_path / "results.csv"
    save(path, "NEWYORK", "passenger", "available")
    save(path, "TAKEN", "passenger", "unavailable")
    save(path, "MOTO", "motorcycle", "unavailable")

    recent = load_recent(path, "passenger")
    assert set(recent) == {"NEWYORK", "TAKEN"}
    assert recent["NEWYORK"]["status"] == "available"
    assert recent["TAKEN"]["status"] == "unavailable"


def test_cache_ignores_stale_rows_errors_and_other_types(tmp_path):
    path = tmp_path / "results.csv"
    old = (datetime.now() - timedelta(days=CACHE_DAYS + 1)).isoformat(timespec="seconds")
    now = datetime.now().isoformat(timespec="seconds")
    path.write_text(
        "plate,type,status,checked_at\n"
        f"OLD,passenger,available,{old}\n"
        f"WRONG,commercial,available,{now}\n"
        f"ERROR,passenger,error,{now}\n",
        encoding="utf-8",
    )
    save(path, "NEW", "passenger", "unavailable")

    assert set(load_recent(path, "passenger")) == {"NEW"}


def test_missing_cache_is_empty(tmp_path):
    assert load_recent(tmp_path / "missing.csv", "passenger") == {}


@pytest.fixture
def fake_dmv():
    """A local site whose pages are "challenged" but whose POST leaks the verdict."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _record(self, method, fields=None):
            seen.append((method, urlparse(self.path).path, dict(self.headers), fields or {}))

        def do_GET(self):
            self._record("GET")
            body = CHALLENGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            fields = parse_qs(self.rfile.read(length).decode("utf-8"))
            self._record("POST", fields)
            plate = fields.get("txtPlateNum", [""])[0]
            plate_type = fields.get("rbPlateType", [""])[0]
            if plate == "TAKEN":
                target = "empplatenotavail.cfm"
            elif plate == "BROKEN":
                target = "index.cfm#cf-transaction-error"
            else:
                target = {
                    "SRF": "emppasplatedisplay.cfm",
                    "COM": "empcomplatedisplay.cfm",
                    "MOT": "empmotplatedisplay.cfm",
                }[plate_type]
            self.send_response(302)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_plain_post_gets_verdict_without_loading_challenged_pages(fake_dmv):
    port, seen = fake_dmv

    with DMV(host="127.0.0.1", port=port, scheme="http", timeout=5) as dmv:
        assert dmv.look_up("QX @ 7K", "passenger") == "available"
        assert dmv.look_up("TAKEN", "commercial") == "unavailable"
        assert dmv.look_up("MOTO", "motorcycle") == "available"
        with pytest.raises(TransactionError):
            dmv.look_up("BROKEN", "passenger", retries=0)

    # No page (and therefore no challenge page) is ever requested.
    assert {method for method, _, _, _ in seen} == {"POST"}
    # The action accepts a cookie-less, stateless request.
    assert all("Cookie" not in headers for _, _, headers, _ in seen)

    first_fields = seen[0][3]
    assert first_fields["rbPlateType"] == ["SRF"]
    assert first_fields["txtPlateNum"] == ["QX @ 7K"]
    assert first_fields["btnSubmit"] == ["Continue"]
    assert seen[1][3]["rbPlateType"] == ["COM"]
    assert seen[2][3]["rbPlateType"] == ["MOT"]

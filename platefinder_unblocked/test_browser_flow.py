"""Browser integration test against a tiny local copy of the DMV flow.

    uv run --with pytest --with playwright pytest -q test_browser_flow.py

The fake site mirrors the DMV's form fields and result wording, includes the
form on "not available" result pages (so page reuse is exercised), omits it on
"available" result pages (so reloading the form is exercised), and has a
bot-protection page for the plate TRIGGER. It never touches the real DMV.
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

import pytest

from platefinder_unblocked import DMV, SiteProblem, launch_browser

FORM = """
<form method="post" name="frmGetPlateNumber" action="EmpChoosePlate_Action.cfm">
  <input name="rbPlateType" id="passenger" type="radio" value="SRF">
  <input name="rbPlateType" id="commercial" type="radio" value="COM">
  <input name="rbPlateType" id="motorcycle" type="radio" value="MOT">
  <input name="txtPlateNum" id="txtPlateNum" maxlength="8">
  <button type="submit" name="btnSubmit" value="Continue">Continue</button>
</form>
"""


def _page(body):
    return f"<!doctype html><html><head><meta charset='utf-8'></head><body>{body}</body></html>"


def _available(plate):
    return (
        "<p>Plate Type:&nbsp;Passenger<br>"
        f"Requested Plate Number:&nbsp;{plate}<br>"
        "This plate combination is available to request.</p>"
    )


def _unavailable(plate):
    return (
        "<p>Plate Type:&nbsp;Passenger<br>"
        f"Plate Number:&nbsp;{plate}<br><br>"
        "Sorry, this plate combination is not available.</p>"
    )


@pytest.fixture
def fake_dmv():
    log = []
    taken = {"TAKEN"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _record(self):
            path = urlparse(self.path).path
            if path.startswith("/platespersonalized") and not path.endswith("favicon.ico"):
                log.append((self.command, self.path))

        def _send(self, status, html, headers=None):
            body = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._record()
            parsed = urlparse(self.path)
            if parsed.path in ("/platespersonalized/", "/platespersonalized/index.cfm"):
                self._send(200, _page(FORM))
            elif parsed.path == "/platespersonalized/emppasplatedisplay.cfm":
                plate = parse_qs(parsed.query).get("plate", [""])[0]
                # No form here: the next lookup has to load the form URL again.
                self._send(200, _page(_available(plate)))
            elif parsed.path == "/platespersonalized/empplatenotavail.cfm":
                plate = parse_qs(parsed.query).get("plate", [""])[0]
                # The form stays here: the next lookup should reuse it.
                self._send(200, _page(_unavailable(plate) + FORM))
            else:
                self.send_error(404)

        def do_POST(self):
            self._record()
            parsed = urlparse(self.path)
            if parsed.path != "/platespersonalized/EmpChoosePlate_Action.cfm":
                self.send_error(404)
                return
            length = int(self.headers.get("Content-Length", 0))
            fields = parse_qs(self.rfile.read(length).decode("utf-8"))
            plate = fields.get("txtPlateNum", [""])[0]
            if plate == "TRIGGER":
                self._send(
                    200,
                    _page("Please enable JavaScript to view the page content.<br>Your support ID is: 12345"),
                )
                return
            result = "empplatenotavail.cfm" if plate.upper() in taken else "emppasplatedisplay.cfm"
            self.send_response(303)
            self.send_header("Location", f"{result}?plate={quote(plate)}")
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/platespersonalized/", log
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_browser_flow_matches_dmv_form(fake_dmv):
    sync_api = pytest.importorskip("playwright.sync_api")
    url, log = fake_dmv

    with sync_api.sync_playwright() as p:
        try:
            browser, _ = launch_browser(p, "auto", headless=True)
        except SiteProblem as e:
            pytest.skip(f"no browser for the integration test: {e}")
        try:
            page = browser.new_page()
            page.set_default_timeout(5_000)
            dmv = DMV(page, url)

            assert dmv.look_up("GOODPLAT", "passenger") == "available"
            assert dmv.look_up("TAKEN", "passenger") == "unavailable"
            assert dmv.look_up("ALSOGOOD", "passenger") == "available"
            with pytest.raises(SiteProblem, match="bot protection"):
                dmv.look_up("TRIGGER", "passenger")
        finally:
            browser.close()

    action = "/platespersonalized/EmpChoosePlate_Action.cfm"
    assert log == [
        ("GET", "/platespersonalized/"),
        ("POST", action),
        ("GET", "/platespersonalized/emppasplatedisplay.cfm?plate=GOODPLAT"),
        # no form on the available page, so reload the form
        ("GET", "/platespersonalized/"),
        ("POST", action),
        ("GET", "/platespersonalized/empplatenotavail.cfm?plate=TAKEN"),
        # form is on the unavailable page, so it is reused (no GET in between)
        ("POST", action),
        ("GET", "/platespersonalized/emppasplatedisplay.cfm?plate=ALSOGOOD"),
        # challenge page for TRIGGER
        ("GET", "/platespersonalized/"),
        ("POST", action),
    ]

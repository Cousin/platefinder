#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Check which personalized NY license plates are available to order.

    ./platefinder_fullunblock.py "GO 4 IT" NYC@FAN      check plates given as arguments
    ./platefinder_fullunblock.py -f ideas.txt           check a list, one plate per line

Unlike platefinder.py and platefinder_unblocked.py, this does not open a browser
or load the DMV's result pages.  The F5 bot-protection challenge is served on
those page loads, but the form's POST action still returns the availability
verdict in its 302 Location header.  Reading just that header avoids the
challenge entirely.  See the repository README for the vulnerability analysis.

Use @ for the New York State image.  It only ever performs the availability
search (step 1 of 4); it never starts an order.  Only run it where you have
permission to test the site.
"""

from __future__ import annotations

import argparse
import csv
import http.client
import re
import ssl
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from queue import Queue
from urllib.parse import urlencode, urlparse

URL = "https://transact3.dmv.ny.gov/platespersonalized/"
ORIGIN = "https://transact3.dmv.ny.gov"
HOST = "transact3.dmv.ny.gov"
ACTION_PATH = "/platespersonalized/EmpChoosePlate_Action.cfm"
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results.csv"
FIELDS = ["plate", "type", "status", "checked_at"]
MAX_LENGTH = {"passenger": 8, "commercial": 8, "motorcycle": 6}
PLATE_TYPE_CODES = {"passenger": "SRF", "commercial": "COM", "motorcycle": "MOT"}
MIN_DELAY = 0.0
DEFAULT_DELAY = 0.15
MAX_WORKERS = 16
CACHE_DAYS = 7
TRANSACTION_RETRIES = 1

# The search action rejects requests that do not look like a browser form submit.
# These are the same ordinary headers a real form submission carries.  No
# browser automation, JavaScript, or challenge cookie is involved.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type": "application/x-www-form-urlencoded",
    "Referer": URL,
    "Origin": ORIGIN,
}

CHALLENGE_TEXT = "Your support ID is"  # shown by the DMV's bot protection
CHALLENGE_NOSCRIPT = "Please enable JavaScript to view the page content."
TRANSACTION_TEXT = "TRANSACTION ERROR (CF)"

AVAILABLE_PAGES = frozenset(
    {
        "emppasplatedisplay.cfm",  # passenger
        "empcomplatedisplay.cfm",  # commercial
        "empmotplatedisplay.cfm",  # motorcycle
    }
)
UNAVAILABLE_PAGE = "empplatenotavail.cfm"


class SiteProblem(Exception):
    """The site did something unexpected, so the run should stop."""


class TransactionError(Exception):
    """The DMV's search action returned its generic transaction error."""


def normalize(raw):
    return raw.strip().upper()


def problem_with(plate, plate_type):
    """Return why the DMV's published rules forbid this plate, or None."""
    longest = MAX_LENGTH[plate_type]
    if not 2 <= len(plate) <= longest:
        return f"must be 2 to {longest} characters, this is {len(plate)}"
    if bad := sorted(set(re.findall(r"[^A-Z0-9 @]", plate))):
        return f"can't contain {' '.join(bad)}"
    if "@" in plate:
        if plate_type == "motorcycle":
            return "motorcycle plates can't use the state image (@)"
        if plate.count("@") > 1:
            return "only one state image (@) is allowed"
        if plate[0] == "@" or plate[-1] == "@":
            return "the state image (@) can't be first or last"
    if re.fullmatch(r"[A-Z]{3}\d{4}|\d{5}[A-Z]{2}", plate):
        return "this pattern is reserved by the DMV"
    return None


def classify_response(status, location, body):
    """Turn one POST response into 'available' or 'unavailable'.

    The verdict is in the Location header of the 302.  The result page itself,
    and therefore the F5 challenge protecting it, is never requested.
    """
    if isinstance(body, (bytes, bytearray)):
        text = body.decode("utf-8", "replace")
    else:
        text = body or ""

    if CHALLENGE_TEXT in text or CHALLENGE_NOSCRIPT in text:
        raise SiteProblem(
            "the DMV's bot protection stepped in. Leave it a while before trying again"
        )

    if status in (301, 302, 303, 307, 308):
        target = location or ""
        if "cf-transaction-error" in target.lower():
            raise TransactionError(
                "the DMV search action returned a transaction error"
            )
        page = urlparse(target).path.rsplit("/", 1)[-1].lower()
        if page in AVAILABLE_PAGES:
            return "available"
        if page == UNAVAILABLE_PAGE:
            return "unavailable"
        if page == "index.cfm":
            raise TransactionError(
                "the DMV sent the search action back to the form (transaction/session error)"
            )
        raise SiteProblem(
            f"the DMV redirected somewhere unexpected: {target or '(no Location)'}"
        )

    lowered = text.lower()
    if TRANSACTION_TEXT.lower() in lowered or "cf-transaction-error" in lowered:
        raise TransactionError(
            "the DMV search action returned a transaction error"
        )
    raise SiteProblem(f"the DMV answered with HTTP {status} and no usable result")


class DMV:
    """The DMV's availability search over plain HTTPS.

    One instance keeps one keep-alive connection and sends no cookies.  The
    search action is stateless and does not require the F5 challenge cookie.
    """

    def __init__(
        self,
        *,
        host=HOST,
        port=None,
        scheme="https",
        action_path=ACTION_PATH,
        timeout=20.0,
        headers=None,
    ):
        self.host = host
        self.port = port
        self.scheme = scheme
        self.action_path = action_path
        self.timeout = timeout
        self.headers = dict(DEFAULT_HEADERS if headers is None else headers)
        self._ssl_context = ssl.create_default_context() if scheme == "https" else None
        self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()

    def _new_connection(self):
        if self.scheme == "https":
            return http.client.HTTPSConnection(
                self.host,
                self.port,
                timeout=self.timeout,
                context=self._ssl_context,
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _post(self, plate, plate_type):
        """POST one plate and return (status, Location, body)."""
        fields = {
            "rbPlateType": PLATE_TYPE_CODES[plate_type],
            "txtPlateNum": plate,
            "btnSubmit": "Continue",
        }
        body = urlencode(fields).encode("ascii")
        headers = dict(self.headers)
        headers["Content-Length"] = str(len(body))

        last_error = None
        for attempt in range(3):
            try:
                if self._conn is None:
                    self._conn = self._new_connection()
                self._conn.request("POST", self.action_path, body=body, headers=headers)
                reply = self._conn.getresponse()
                data = reply.read()
                return reply.status, reply.getheader("Location"), data
            except (http.client.HTTPException, OSError) as error:
                last_error = error
                self.close()
                if attempt < 2:
                    time.sleep(0.2 * (attempt + 1))
        raise SiteProblem(f"network error talking to the DMV: {last_error}") from last_error

    def look_up(self, plate, plate_type, retries=TRANSACTION_RETRIES):
        """Submit one plate and return 'available' or 'unavailable'."""
        for attempt in range(retries + 1):
            status, location, body = self._post(plate, plate_type)
            try:
                return classify_response(status, location, body)
            except TransactionError:
                if attempt >= retries:
                    raise
                self.close()
                time.sleep(0.2)


def load_recent(path, plate_type):
    """Latest real result per plate from the last CACHE_DAYS days."""
    path = Path(path)
    if not path.exists():
        return {}
    cutoff = datetime.now() - timedelta(days=CACHE_DAYS)
    recent = {}
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("type") != plate_type:
                continue
            # Errors are never cached, so a rerun can try those plates again.
            if row.get("status") not in ("available", "unavailable"):
                continue
            plate = row.get("plate")
            if not plate:
                continue
            try:
                checked_at = datetime.fromisoformat(row["checked_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if checked_at > cutoff:
                recent[plate] = row
    return recent


def save(path, plate, plate_type, status):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(FIELDS)
        writer.writerow([plate, plate_type, status, datetime.now().isoformat(timespec="seconds")])


def parse_args():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("plates", nargs="*", help="plates to check; quote any with spaces")
    parser.add_argument("-f", "--file", type=Path, help="text file, one plate per line, # for comments")
    parser.add_argument("-t", "--type", choices=MAX_LENGTH, default="passenger", help="default: passenger")
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"gap between a worker's lookups in seconds (default {DEFAULT_DELAY:g}, minimum {MIN_DELAY:g})",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help=f"parallel HTTPS workers (default 1, maximum {MAX_WORKERS})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="network timeout per attempt in seconds (default 20)",
    )
    parser.add_argument("--fresh", action="store_true", help="look up again even if checked recently")
    parser.add_argument(
        "--results", type=Path, default=RESULTS, help="results CSV path (default: results.csv beside the script)"
    )
    args = parser.parse_args()
    if args.delay < MIN_DELAY:
        parser.error(f"--delay must be at least {MIN_DELAY:g} seconds")
    if not 1 <= args.workers <= MAX_WORKERS:
        parser.error(f"--workers must be between 1 and {MAX_WORKERS}")
    if args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    if args.file:
        try:
            lines = args.file.read_text(encoding="utf-8").splitlines()
        except OSError as e:
            parser.error(f"can't read {args.file}: {e.strerror}")
        args.plates += [line.split("#")[0] for line in lines]
    args.plates = list(dict.fromkeys(p for p in map(normalize, args.plates) if p))
    if not args.plates:
        parser.error("give me some plates to check, or a list with -f ideas.txt")
    return args


def _worker(plates, plate_type, delay, timeout, stop, results):
    client = None
    try:
        try:
            client = DMV(timeout=timeout)
        except Exception as error:
            results.put(("stop", plates[0] if plates else None, None, f"{type(error).__name__}: {error}"))
            stop.set()
            return
        for index, plate in enumerate(plates):
            if stop.is_set():
                break
            if index and delay and stop.wait(delay):
                break
            try:
                status = client.look_up(plate, plate_type)
            except TransactionError as error:
                results.put(("plate", plate, "error", str(error)))
            except SiteProblem as error:
                results.put(("stop", plate, None, str(error)))
                stop.set()
                break
            except Exception as error:  # keep a thread failure from hanging the run
                results.put(("stop", plate, None, f"{type(error).__name__}: {error}"))
                stop.set()
                break
            else:
                results.put(("plate", plate, status, ""))
    finally:
        if client is not None:
            client.close()
        results.put(("done", None, None, ""))


def run_batch(plates, args, report, results_path):
    """Check every plate with one or more workers.

    Returns (stopped_message_or_None, number_of_transaction_errors).
    """
    worker_count = max(1, min(args.workers, len(plates)))
    chunks = [plates[i::worker_count] for i in range(worker_count)]
    stop = threading.Event()
    results = Queue()
    threads = [
        threading.Thread(
            target=_worker,
            args=(chunk, args.type, args.delay, args.timeout, stop, results),
            daemon=True,
        )
        for chunk in chunks
        if chunk
    ]
    for thread in threads:
        thread.start()

    pending = len(threads)
    handled = 0
    errors = 0
    stopped = None
    while pending:
        kind, plate, status, note = results.get()
        if kind == "done":
            pending -= 1
        elif kind == "stop":
            if stopped is None:
                stopped = (plate, note)
        else:
            handled += 1
            if status == "error":
                errors += 1
                report(plate, "error", note)
            else:
                save(results_path, plate, args.type, status)
                report(plate, status)
    for thread in threads:
        thread.join()

    not_checked = len(plates) - handled
    stopped_message = None
    if stopped is not None:
        plate, note = stopped
        stopped_message = (
            f"Stopped at {plate!r}: {note}\n"
            f"{not_checked} not checked. Finished results are saved, so rerun to continue."
        )
    return stopped_message, errors


def main():
    args = parse_args()
    recent = {} if args.fresh else load_recent(args.results, args.type)
    available = []
    work = []

    def report(plate, status, note=""):
        print(f"  {plate:<8}  {status:<11}  {note}".rstrip(), flush=True)
        if status == "available":
            available.append(plate)

    for plate in args.plates:
        if problem := problem_with(plate, args.type):
            report(plate, "invalid", problem)
        elif plate in recent:
            report(plate, recent[plate]["status"], f"(checked {recent[plate]['checked_at'][:10]})")
        else:
            work.append(plate)

    stopped = None
    errors = 0
    if work:
        stopped, errors = run_batch(work, args, report, args.results)

    if available:
        print(f"\nAvailable to request: {', '.join(available)}")
        print(f"Order at {URL} (the DMV still reviews every request)")
    elif stopped is None and errors == 0:
        print("\nNone available.")
    if errors:
        print(
            f"\n{errors} plate(s) hit a DMV transaction error and were not cached; "
            "rerun to retry."
        )
    if stopped:
        sys.exit(f"\n{stopped}")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nCancelled. Finished results are saved in results.csv.")

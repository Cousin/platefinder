#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright>=1.49"]
# ///
"""Check which personalized NY license plates are available to order.

    ./platefinder_unblocked.py "GO 4 IT" NYC@FAN      check plates given as arguments
    ./platefinder_unblocked.py -f ideas.txt           check a list, one plate per line

A headless, faster version of platefinder.py. It uses the DMV's normal search
form and reads the normal result page. One browser and page stay open for the
whole run, the form is reused whenever the result page still has it, and
navigation events are waited on instead of fixed pauses.

It does not defeat bot protection. If the DMV serves its challenge page, the
run stops and finished results are saved; rerun later to continue. Results are
appended to results.csv, and plates checked in the last week are not looked up
again unless you pass --fresh.

Use @ for the New York State image. It only ever performs the availability
search (step 1 of 4); it never starts an order.
"""

import argparse
import csv
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

URL = "https://transact3.dmv.ny.gov/platespersonalized/"
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results.csv"
FIELDS = ["plate", "type", "status", "checked_at"]
MAX_LENGTH = {"passenger": 8, "commercial": 8, "motorcycle": 6}
MIN_DELAY = 0.5
DEFAULT_DELAY = 1.0
CACHE_DAYS = 7

RESULT_TEXT = re.compile(r"this plate combination is (not )?available", re.IGNORECASE)
PLATE_TEXT = re.compile(r"Plate Number:[^\S\r\n]*([^\r\n]+)")
FORM_INPUT = "#txtPlateNum"
SUBMIT_BUTTON = "button[name=btnSubmit]"

CHALLENGE_TEXT = "Your support ID is"  # shown by the DMV's bot protection


class SiteProblem(Exception):
    """The site did something unexpected, so the run should stop."""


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


def read_result(page_text, plate):
    """Turn the results page into 'available' or 'unavailable'.

    The site says "not available" both for plates someone has and for plates it
    won't allow, so there is no way to tell those apart.
    """
    verdict = RESULT_TEXT.search(page_text)
    shown = PLATE_TEXT.search(page_text)
    if not verdict or not shown:
        raise SiteProblem("the results page didn't look as expected")
    # Guards against reading a stale result that belongs to another plate.
    if shown.group(1).split() != plate.split():
        raise SiteProblem(f"asked about {plate!r} but the site answered for {shown.group(1)!r}")
    return "unavailable" if verdict.group(1) else "available"


def stop_if_challenged(html):
    if CHALLENGE_TEXT in html:
        raise SiteProblem("the DMV's bot protection stepped in. Leave it a while before trying again")


def _site_problem(error):
    """First line of a Playwright error, without the multi-line call log."""
    return SiteProblem(error.message.splitlines()[0] or str(error))


class DMV:
    """The DMV's availability form, driven through one open browser page.

    Each lookup performs one normal form submission. The page is reused as-is
    when the result still contains the form; otherwise the form URL is loaded
    again. Nothing here calls the search endpoint directly, injects scripts,
    changes the browser's fingerprint, or tries again after a bot-protection
    challenge.
    """

    def __init__(self, page, url=URL):
        self.page = page
        self.url = url

    def _has_form(self):
        return self.page.locator(FORM_INPUT).count() > 0

    def open_form(self):
        from playwright.sync_api import Error

        try:
            reply = self.page.goto(self.url, wait_until="domcontentloaded")
            if reply is None:
                raise SiteProblem("the DMV didn't return a page")
            stop_if_challenged(reply.text())
            if not self._has_form():
                stop_if_challenged(self.page.inner_text("body"))
                raise SiteProblem("the DMV's search form wasn't on the page")
        except Error as e:
            raise _site_problem(e) from e

    def look_up(self, plate, plate_type):
        """Submit one plate and return 'available' or 'unavailable'."""
        from playwright.sync_api import Error

        try:
            if not self._has_form():
                self.open_form()
            self.page.check(f"#{plate_type}")
            self.page.fill(FORM_INPUT, plate)
            with self.page.expect_navigation(wait_until="domcontentloaded") as navigation:
                self.page.click(SUBMIT_BUTTON)
            reply = navigation.value
            if reply is not None:
                stop_if_challenged(reply.text())
            text = self.page.inner_text("body")
            stop_if_challenged(text)
            return read_result(text, plate)
        except Error as e:
            raise _site_problem(e) from e


def launch_browser(playwright, choice, headless):
    """Start the first available browser. Returns (browser, name_used)."""
    from playwright.sync_api import Error

    # "chromium" is Playwright's full Chromium; None is its bundled build.
    candidates = {
        "auto": ["chrome", "chromium", None],
        "chrome": ["chrome"],
        "chromium": ["chromium", None],
    }[choice]
    problems = []
    for name in candidates:
        try:
            browser = playwright.chromium.launch(channel=name, headless=headless)
            return browser, name or "bundled chromium"
        except Error as e:
            problems.append(f"{name or 'bundled chromium'}: {e.message.splitlines()[0]}")
    raise SiteProblem(
        "couldn't start a browser ("
        + "; ".join(problems)
        + "). Install Google Chrome, or run: uv run --with playwright playwright install chromium"
    )


def load_recent(path, plate_type):
    """Latest result per plate from the last CACHE_DAYS days."""
    path = Path(path)
    if not path.exists():
        return {}
    cutoff = datetime.now() - timedelta(days=CACHE_DAYS)
    with path.open(newline="") as f:
        return {
            row["plate"]: row
            for row in csv.DictReader(f)
            if row["type"] == plate_type and datetime.fromisoformat(row["checked_at"]) > cutoff
        }


def save(path, plate, plate_type, status):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as f:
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
        help=f"seconds between lookups (default {DEFAULT_DELAY:g}, minimum {MIN_DELAY:g})",
    )
    parser.add_argument("--fresh", action="store_true", help="look up again even if checked recently")
    parser.add_argument(
        "--results", type=Path, default=RESULTS, help="results CSV path (default: results.csv beside the script)"
    )
    parser.add_argument(
        "--browser",
        choices=("auto", "chrome", "chromium"),
        default="auto",
        help="browser to run headless (default: auto, Chrome then Playwright Chromium)",
    )
    parser.add_argument("--headed", action="store_true", help="show the browser window (default: headless)")
    args = parser.parse_args()
    if args.delay < MIN_DELAY:
        parser.error(f"--delay must be at least {MIN_DELAY:g} seconds, to go easy on the DMV's site")
    if args.file:
        try:
            lines = args.file.read_text().splitlines()
        except OSError as e:
            parser.error(f"can't read {args.file}: {e.strerror}")
        args.plates += [line.split("#")[0] for line in lines]
    args.plates = list(dict.fromkeys(p for p in map(normalize, args.plates) if p))
    if not args.plates:
        parser.error("give me some plates to check, or a list with -f ideas.txt")
    return args


def main():
    args = parse_args()
    recent = {} if args.fresh else load_recent(args.results, args.type)
    available, queue = [], []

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
            queue.append(plate)

    stopped = None
    if queue:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser, _ = launch_browser(p, args.browser, headless=not args.headed)
            except SiteProblem as e:
                sys.exit(f"  {e}")
            try:
                page = browser.new_page()
                page.set_default_timeout(20_000)
                dmv = DMV(page)
                for i, plate in enumerate(queue):
                    if i:
                        time.sleep(args.delay)
                    try:
                        status = dmv.look_up(plate, args.type)
                    except SiteProblem as e:
                        stopped = (
                            f"Stopped at {plate!r}: {e}\n"
                            f"{len(queue) - i} not checked. Finished results are saved, so rerun to continue."
                        )
                        break
                    save(args.results, plate, args.type, status)
                    report(plate, status)
            finally:
                browser.close()

    if available:
        print(f"\nAvailable to request: {', '.join(available)}")
        print(f"Order at {URL} (the DMV still reviews every request)")
    elif not stopped:
        print("\nNone available.")
    if stopped:
        sys.exit(f"\n{stopped}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nCancelled. Finished results are saved.")

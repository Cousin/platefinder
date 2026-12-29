#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright>=1.49"]
# ///
"""Check which personalized NY license plates are available to order.

    ./platefinder.py "GO 4 IT" NYC@FAN      check plates given as arguments
    ./platefinder.py -f ideas.txt           check a list, one plate per line

Use @ for the New York State image. Results are appended to results.csv, and
plates checked in the last week are not looked up again unless you pass --fresh.

Drives your installed Chrome in a visible window. It only ever performs the
availability search (step 1 of 4); it never starts an order. It stops if the
DMV's bot protection steps in.
"""

import argparse
import csv
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

URL = "https://transact3.dmv.ny.gov/platespersonalized/"
RESULTS = Path(__file__).with_name("results.csv")
FIELDS = ["plate", "type", "status", "checked_at"]
MAX_LENGTH = {"passenger": 8, "commercial": 8, "motorcycle": 6}
MIN_DELAY = 1.0
CACHE_DAYS = 7

RESULT_TEXT = re.compile(r"this plate combination is (not )?available", re.I)
PLATE_TEXT = re.compile(r"Plate Number:[^\S\r\n]*([^\r\n]+)")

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


def look_up(page, plate, plate_type):
    """Search for one plate by filling in the form, as a person would.

    Posting searches with fetch() from the open page takes half a second instead
    of three, but it sets off the site's bot protection. Don't go back to that.
    """
    from playwright.sync_api import Error

    try:
        reply = page.goto(URL, wait_until="domcontentloaded")
        stop_if_challenged(reply.text())
        page.check(f"#{plate_type}")
        page.fill("#txtPlateNum", plate)
        with page.expect_navigation(wait_until="domcontentloaded") as navigation:
            page.click("button[name=btnSubmit]")
        stop_if_challenged(navigation.value.text())
        return read_result(page.inner_text("body"), plate)
    except Error as e:
        raise SiteProblem(e.message.splitlines()[0]) from e


def load_recent(plate_type):
    """Latest result per plate from the last CACHE_DAYS days."""
    if not RESULTS.exists():
        return {}
    cutoff = datetime.now() - timedelta(days=CACHE_DAYS)
    with RESULTS.open(newline="") as f:
        return {
            row["plate"]: row
            for row in csv.DictReader(f)
            if row["type"] == plate_type and datetime.fromisoformat(row["checked_at"]) > cutoff
        }


def save(plate, plate_type, status):
    is_new = not RESULTS.exists()
    with RESULTS.open("a", newline="") as f:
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
    parser.add_argument("--delay", type=float, default=2.0, help="seconds between lookups (default 2, minimum 1)")
    parser.add_argument("--fresh", action="store_true", help="look up again even if checked recently")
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
    recent = {} if args.fresh else load_recent(args.type)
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
        from playwright.sync_api import Error, sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=False)
            except Error as e:
                sys.exit(f"Couldn't open Google Chrome: {e.message.splitlines()[0]}")
            page = browser.new_page()
            page.set_default_timeout(20_000)
            if len(queue) > 20:
                print(f"  Looking up {len(queue)} plates, about {len(queue) * (args.delay + 3) / 60:.0f} min\n", flush=True)
            for i, plate in enumerate(queue):
                if i:
                    time.sleep(args.delay)
                try:
                    status = look_up(page, plate, args.type)
                except SiteProblem as e:
                    stopped = f"Stopped at {plate!r}: {e}\n{len(queue) - i} not checked. Finished results are saved, so rerun to continue."
                    break
                save(plate, args.type, status)
                report(plate, status)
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
        sys.exit("\nCancelled. Finished results are saved in results.csv.")

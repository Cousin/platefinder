# platefinder

Three generations of a tool for checking whether personalized New York license
plates are available to order on the NY DMV's
`transact3.dmv.ny.gov/platespersonalized/` site.

All three perform only the availability search (step 1 of 4). None of them adds
a plate to a cart or starts an order.

> **Authorized use only.** `platefinder_fullunblock` intentionally bypasses the
> site's bot protection. Use these tools only against systems you have
> permission to test.

## The three tools at a glance

| | `platefinder.py` | `platefinder_unblocked/` | `platefinder_fullunblock/` |
| --- | --- | --- | --- |
| How it talks to the DMV | Playwright drives installed Chrome through the form and result page | Playwright drives headless Chrome/Chromium through the form and result page | Plain HTTPS `POST` directly to the search action; no browser |
| Browser | Visible Chrome window (`headless=False`) | Headless by default (`--headed` available) | None |
| F5 bot protection | Stops when the challenge appears | Stops when the challenge appears | Never loads the challenged pages; reads the verdict from the POST's `302 Location` header |
| Source of the verdict | Parsed from result-page text | Parsed from result-page text | `Location` value of the POST response |
| Default / minimum delay | 2s / 1s | 1s / 0.5s | 0.15s / 0s |
| Parallelism | Single page | Single page | 1–16 workers (`--workers`) |
| Results | `results.csv` beside the script | `results.csv` beside the script, or `--results PATH` | `results.csv` beside the script, or `--results PATH` |
| Extra options | — | `--browser`, `--headed`, `--results` | `--workers`, `--timeout`, `--results` |
| Dependencies | Python 3.11+, uv, Playwright, Chrome | Python 3.11+, uv, Playwright, Chrome/Chromium | Python 3.11+, standard library only |

All three share the same input rules (`2–8` characters for passenger and
commercial, `2–6` for motorcycle; letters, digits, spaces, and `@` for the
state image), the same reserved-pattern checks, a seven-day results cache, and
the same CLI shape (`plates`, `-f`, `-t`, `--delay`, `--fresh`).

## 1. `platefinder.py` — the original

This is the first version. It launches the installed Google Chrome in a
visible window, opens the DMV form for every lookup, fills it in, clicks
Continue, waits for the navigation, and reads the result from the page body.

It is deliberately slow and conservative:

- fixed default 2-second gap between lookups, with a 1-second floor;
- a visible browser so a person can watch what is happening;
- stops immediately and exits non-zero if the response contains the F5
  `Your support ID is ...` marker;
- appends each finished result to `results.csv` so a rerun can continue from
  the cache.

This version and the next one both fail when F5 starts challenging the page
loads. They have no way to get the answer without loading a challenged result
page.

```bash
./platefinder.py "GO 4 IT" NYC@FAN
./platefinder.py -f ideas.txt
```

## 2. `platefinder_unblocked/platefinder_unblocked.py` — faster, still stopped by F5

This is a performance rewrite of the original, not a bypass. The important
changes are:

- **Headless by default.** A browser window no longer opens unless `--headed`
  is passed.
- **Form reuse.** If the result page still contains the search form, the next
  plate is submitted from that page instead of reloading the form URL.
- **Lower gap.** Default 1 second, half-second floor.
- **Browser choice.** `--browser auto|chrome|chromium` tries installed Chrome
  and then Playwright's Chromium.
- **Scriptable.** `DMV(page, url=...)` exposes `look_up()` and `open_form()`,
  and the CLI has `--results`.

It still uses the normal form and reads the normal result page, and it still
stops when F5 serves a challenge. It does not solve CAPTCHAs, spoof
fingerprints, rotate proxies, or retry around a block.

```bash
./platefinder_unblocked/platefinder_unblocked.py "GO 4 IT"
./platefinder_unblocked/platefinder_unblocked.py -f ideas.txt
```

## 3. `platefinder_fullunblock/platefinder_fullunblock.py` — the bypass

This is the version that gets past the bot protection. It does not solve,
spoof, or retry around the F5 challenge. It avoids the challenged pages
entirely:

1. The form posts `rbPlateType`, `txtPlateNum`, and `btnSubmit` to
   `/platespersonalized/EmpChoosePlate_Action.cfm`.
2. That action is not behind the page challenge. It is also stateless: it
   accepts a cookie-less request, so no form load or session token is needed.
3. The action returns `302 Found` with the verdict already encoded in the
   `Location` header:

   - `emppasplatedisplay.cfm` (passenger), `empcomplatedisplay.cfm`
     (commercial), or `empmotplatedisplay.cfm` (motorcycle) — **available**
   - `empplatenotavail.cfm` — **unavailable**

4. The client reads only the `Location` header and discards the response. It
   never follows the redirect, so it never receives the F5 challenge page.

This makes the tool faster and much simpler: standard-library HTTPS, one
keep-alive connection per worker, no cookies, no JavaScript, no browser.
`--workers` adds parallel connections and `--delay` can go down to zero.

It also handles an application quirk: some inputs make the site return
`index.cfm#cf-transaction-error` or a ColdFusion `TRANSACTION ERROR (CF)` page.
Those are reported as `error`, retried once, and not cached; they are not
verdicts.

```bash
./platefinder_fullunblock/platefinder_fullunblock.py --fresh "QXZ7KVW"
./platefinder_fullunblock/platefinder_fullunblock.py -f ideas.txt \
    --workers 4 --delay 0
```

### In one sentence

`platefinder.py` is the slow visible-browser original,
`platefinder_unblocked` is the faster headless browser version that still
stops at the F5 page challenge, and `platefinder_fullunblock` is the browser-free
version that reads the availability answer from an unprotected POST redirect.

## Tests

```bash
# Original pure-logic tests
uv run --with pytest pytest -q test_platefinder.py

# Unblocked unit tests plus the local browser-flow test
(cd platefinder_unblocked && uv run --with pytest --with playwright pytest -q)

# Full-unblock tests: offline, no browser or network needed
(cd platefinder_fullunblock && uv run --with pytest pytest -q)
```

The `platefinder_unblocked` test suite uses a local fake DMV server and a
headless browser; its browser test is skipped if no usable browser is
available. The `platefinder_fullunblock` suite uses a local mock whose GET
pages return an F5-style challenge while its POST action returns verdicts.

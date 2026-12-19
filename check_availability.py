"""
Massage availability checker.

Watches a Schedulista calendar (a standard jQuery UI datepicker) and sends an
ntfy push when a Sunday in the target month(s) becomes bookable.

Environment variables
  NTFY_TOPIC     your ntfy channel name (stored as a GitHub secret)
  MODE           check (default) | test | discover
                   check     look for open Sundays, alert on NEW ones
                   test      send a fake alert to confirm your phone buzzes
                   discover  scan, then save a screenshot, the page HTML and
                             network traffic into ./debug for troubleshooting
  TARGET_MONTHS  comma-separated month numbers, default "2" (February)
"""
import json
import os
import sys
import traceback
import urllib.request
from datetime import date
from pathlib import Path

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

URL = ("https://www.schedulista.com/schedule/solbodywork/choose_time"
       "?provider_id=1073883100&service_id=1074233573")

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
MODE = (os.environ.get("MODE") or "check").strip()


def parse_months(raw):
    months = {int(x) for x in (raw or "").replace(" ", "").split(",") if x.isdigit()}
    return {m for m in months if 1 <= m <= 12} or {2}


TARGET_MONTHS = parse_months(os.environ.get("TARGET_MONTHS"))
TARGET_WEEKDAY = 6          # Monday=0 ... Sunday=6
MAX_MONTH_CLICKS = 8        # safety stop; her calendar shows about 6 months
ALERT_AFTER_FAILURES = 3    # failed runs in a row before a "broken" alert
REMIND_EVERY = 24           # then remind every N failed runs

STATE_FILE = Path("state.json")
DEBUG_DIR = Path("debug")

# ---------------------------------------------------------------------------
# Selectors, taken from the real page's markup (jQuery UI datepicker).
#  - Open days:   <td data-handler="selectDay" data-year=".." data-month="..">
#                   <a data-date="..">
#                 (data-month counts from 0, so 11 = December)
#  - Closed days: <td class="ui-datepicker-unselectable ui-state-disabled">
# ---------------------------------------------------------------------------
CALENDAR = "#datepicker"
TITLE = "#datepicker .ui-datepicker-title"
NEXT = "#datepicker a.ui-datepicker-next"
SPINNER = "#datepicker-spinner"
OPEN_DAY_CELLS = '#datepicker td[data-handler="selectDay"]'

JS_READ_CELLS = """els => els.map(td => {
    const a = td.querySelector('a');
    return {y: td.getAttribute('data-year'),
            m: td.getAttribute('data-month'),
            d: a ? a.getAttribute('data-date') : null};
})"""
JS_TITLE_CHANGED = ("old => document.querySelector("
                    "'#datepicker .ui-datepicker-title').innerText.trim() !== old")


class RateLimited(Exception):
    pass


# --------------------------------------------------------------------------
# Notifications and saved state
# --------------------------------------------------------------------------
def notify(title, message, priority="default"):
    if not NTFY_TOPIC:
        raise RuntimeError("NTFY_TOPIC secret is not set.")
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Click": URL},
    )
    urllib.request.urlopen(req, timeout=20)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"notified": [], "fail_streak": 0}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# --------------------------------------------------------------------------
# Reading the calendar
# --------------------------------------------------------------------------
def raise_if_rate_limited(page):
    if "too many requests" in page.inner_text("body").lower():
        raise RateLimited("Schedulista answered 'too many requests'.")


def settle(page):
    """Wait for the little loading spinner (the availability fetch) to finish."""
    page.wait_for_timeout(600)
    page.wait_for_selector(SPINNER, state="hidden", timeout=20000)
    page.wait_for_timeout(300)


def wait_for_calendar(page):
    try:
        page.wait_for_selector(f"{CALENDAR} .ui-datepicker-calendar", timeout=30000)
    except PWTimeout:
        raise_if_rate_limited(page)
        raise
    settle(page)
    raise_if_rate_limited(page)


def read_open_days(page):
    """Every bookable day in the month currently shown, as date objects."""
    cells = page.eval_on_selector_all(OPEN_DAY_CELLS, JS_READ_CELLS)
    days = set()
    for c in cells:
        if c["y"] is None or c["m"] is None or not c["d"]:
            continue
        days.add(date(int(c["y"]), int(c["m"]) + 1, int(c["d"])))
    return days


def scan_calendar(page):
    """Walk forward month by month until the next arrow is greyed out."""
    open_days = set()
    months_seen = []
    for _ in range(MAX_MONTH_CLICKS + 1):
        title = page.inner_text(TITLE).strip()
        months_seen.append(title)
        open_days |= read_open_days(page)

        next_btn = page.locator(NEXT)
        if "ui-state-disabled" in (next_btn.get_attribute("class") or ""):
            break
        next_btn.click()
        page.wait_for_function(JS_TITLE_CHANGED, arg=title, timeout=15000)
        settle(page)
        raise_if_rate_limited(page)
    return months_seen, open_days


def pick_hits(open_days):
    return sorted(d for d in open_days
                  if d.weekday() == TARGET_WEEKDAY and d.month in TARGET_MONTHS)


# --------------------------------------------------------------------------
# Debug helpers
# --------------------------------------------------------------------------
def save_debug(page, label):
    DEBUG_DIR.mkdir(exist_ok=True)
    page.screenshot(path=str(DEBUG_DIR / f"{label}.png"), full_page=True)
    (DEBUG_DIR / f"{label}.html").write_text(page.content())


def log_response(resp, net_log):
    if resp.request.resource_type in ("xhr", "fetch"):
        entry = {"url": resp.url, "status": resp.status}
        try:
            entry["body"] = resp.text()[:5000]
        except Exception:
            pass
        net_log.append(entry)


# --------------------------------------------------------------------------
# Main flow
# --------------------------------------------------------------------------
def run():
    if MODE == "test":
        notify("Massage checker TEST", "If this buzzed your phone, alerts work.", "high")
        print("Test notification sent.")
        return

    state = load_state()
    net_log = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_context(
            viewport={"width": 1280, "height": 1600}, locale="en-US"
        ).new_page()
        if MODE == "discover":
            page.on("response", lambda r: log_response(r, net_log))

        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60000)
            wait_for_calendar(page)
            months_seen, open_days = scan_calendar(page)
        except Exception:
            try:
                save_debug(page, "failure")
            except Exception:
                pass
            browser.close()
            raise

        if MODE == "discover":
            save_debug(page, "calendar")
            DEBUG_DIR.mkdir(exist_ok=True)
            (DEBUG_DIR / "network.json").write_text(json.dumps(net_log, indent=2))
        browser.close()

    hits = [d.isoformat() for d in pick_hits(open_days)]
    print(f"Months scanned: {months_seen}")
    print(f"All open days: {sorted(d.isoformat() for d in open_days)}")
    print(f"Open target Sundays: {hits}")

    if MODE == "discover":
        print("Discover mode: no alerts sent, state unchanged.")
        return

    new = [h for h in hits if h not in state["notified"]]
    if new:
        nice = ", ".join(f"{date.fromisoformat(h):%a %b} {date.fromisoformat(h).day}"
                         for h in new)
        notify("Massage Sunday open!", f"Newly open: {nice}. Tap to book.", "high")
        print(f"Alert sent for: {new}")

    state["notified"] = hits    # forget closed dates so a reopening alerts again
    state["fail_streak"] = 0
    save_state(state)


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        traceback.print_exc()
        state = load_state()
        streak = state.get("fail_streak", 0) + 1
        state["fail_streak"] = streak
        if streak == ALERT_AFTER_FAILURES or (
                streak > ALERT_AFTER_FAILURES and streak % REMIND_EVERY == 0):
            try:
                notify("Massage checker BROKEN",
                       f"{streak} failed runs in a row. {type(e).__name__}: {e}"[:300])
            except Exception:
                pass
        save_state(state)
        sys.exit(1)

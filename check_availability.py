"""
Massage availability checker.

Watches a Schedulista calendar (a standard jQuery UI datepicker) and sends ONE
ntfy push when a Sunday within the next few months newly becomes bookable. The
push lists every Sunday that is open right now. Nothing is sent when nothing is
open, or when you have already been told about everything that is open.

Environment variables
  NTFY_TOPIC     your ntfy channel name (stored as a GitHub secret)
  MODE           check (default) | resend | test | discover
                   check     alert only when a Sunday NEWLY opens
                   resend    like check, but alert about everything open now
                   test      send a fake alert to confirm your phone buzzes
                   discover  scan, then save a screenshot, the page HTML and
                             network traffic into ./debug for troubleshooting
  MONTHS_AHEAD   how far ahead to look, in months (default 3)
"""
import calendar
import json
import os
import sys
import traceback
import urllib.request
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

URL = ("https://www.schedulista.com/schedule/solbodywork/choose_time"
       "?provider_id=1073883100&service_id=1074233573")

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
MODE = (os.environ.get("MODE") or "check").strip()
VALID_MODES = {"check", "resend", "test", "discover"}

PACIFIC = ZoneInfo("America/Los_Angeles")   # the calendar's own time zone


def parse_months_ahead(raw):
    try:
        n = int((raw or "").strip())
    except ValueError:
        return 3
    return n if 1 <= n <= 6 else 3


MONTHS_AHEAD = parse_months_ahead(os.environ.get("MONTHS_AHEAD"))
TARGET_WEEKDAY = 6          # Monday=0 ... Sunday=6
MAX_MONTH_CLICKS = 8        # safety stop; her calendar shows about 6 months
ALERT_AFTER_FAILURES = 2    # failed runs in a row before a "broken" alert
REMIND_EVERY = 12           # then remind every N failed runs

STATE_FILE = Path("state.json")
DEBUG_DIR = Path("debug")

MONTH_NUMBERS = {name: i for i, name in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], start=1)}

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
# Dates
# --------------------------------------------------------------------------
def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def window():
    """From today (Pacific time) to MONTHS_AHEAD months from today."""
    start = datetime.now(PACIFIC).date()
    return start, add_months(start, MONTHS_AHEAD)


def parse_title(title):
    """'January 2027' -> (2027, 1), or None if it doesn't look like that."""
    parts = title.split()
    if len(parts) == 2 and parts[0] in MONTH_NUMBERS and parts[1].isdigit():
        return int(parts[1]), MONTH_NUMBERS[parts[0]]
    return None


def format_day(d):
    return f"{d:%a %b} {d.day}"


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


def send_alert(hits, new_dates):
    """One message listing every open Sunday; new ones are tagged if mixed in."""
    n = len(hits)
    if n == 1:
        title = f"Massage Sunday open: {format_day(hits[0])}"
    else:
        title = f"Massage: {n} Sundays open"
    mixed = 0 < len(new_dates) < n
    lines = []
    for d in hits:
        tag = " (NEW)" if mixed and d.isoformat() in new_dates else ""
        lines.append(f"{format_day(d)}{tag}")
    notify(title, "\n".join(lines) + "\nTap to book.", "high")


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


def scan_calendar(page, last_month=None):
    """Walk forward month by month. Stops after `last_month` (a (year, month)
    tuple) is read, or when the next arrow is greyed out."""
    open_days = set()
    months_seen = []
    for _ in range(MAX_MONTH_CLICKS + 1):
        title = page.inner_text(TITLE).strip()
        months_seen.append(title)
        open_days |= read_open_days(page)

        shown = parse_title(title)
        if last_month and shown and shown >= last_month:
            break
        next_btn = page.locator(NEXT)
        if "ui-state-disabled" in (next_btn.get_attribute("class") or ""):
            break
        next_btn.click()
        page.wait_for_function(JS_TITLE_CHANGED, arg=title, timeout=15000)
        settle(page)
        raise_if_rate_limited(page)
    return months_seen, open_days


def pick_hits(open_days, start, end):
    return sorted(d for d in open_days
                  if d.weekday() == TARGET_WEEKDAY and start <= d <= end)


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
    if MODE not in VALID_MODES:
        raise ValueError(f"Unknown MODE '{MODE}'. Use one of: {sorted(VALID_MODES)}")

    if MODE == "test":
        notify("Massage checker TEST", "If this buzzed your phone, alerts work.", "high")
        print("Test notification sent.")
        return

    start, end = window()
    print(f"Looking at Sundays from {start} to {end}.")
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
            months_seen, open_days = scan_calendar(page, (end.year, end.month))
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

    hits = pick_hits(open_days, start, end)
    hit_iso = [d.isoformat() for d in hits]
    print(f"Months scanned: {months_seen}")
    print(f"All open days: {sorted(d.isoformat() for d in open_days)}")
    print(f"Open Sundays in window: {hit_iso}")

    if MODE == "discover":
        print("Discover mode: no alerts sent, state unchanged.")
        return

    already = set() if MODE == "resend" else set(state["notified"])
    new = {h for h in hit_iso if h not in already}
    if new:
        send_alert(hits, new)
        print(f"Alert sent. Newly open: {sorted(new)}")
    else:
        print("Nothing new, no alert sent.")

    state["notified"] = hit_iso   # forget closed dates so a reopening alerts again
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

"""
Massage availability checker.

Watches a Schedulista calendar (a standard jQuery UI datepicker) and tells you,
through ntfy, when the set of open Sundays changes:
  * a Sunday newly opens            -> one push listing every open Sunday
  * an announced Sunday disappears  -> one push saying which one(s) are gone
  * every Friday at midday (Pacific) -> a short status ping, even if nothing is open
Every message says which dates were searched. Otherwise it stays quiet.
If the booking page ever stops looking the way this script expects, it fails
loudly (a "BROKEN" alert) instead of quietly reporting that nothing is open.

Environment variables
  NTFY_TOPIC     your ntfy channel name (stored as a GitHub secret)
  MODE           check (default) | resend | weekly | test | discover
                   check     alert on changes (and send the Friday status ping)
                   resend    like check, but alert about everything open now
                   weekly    like check, and also send the status ping right now
                   test      send a fake alert to confirm your phone buzzes
                   discover  scan, then save a screenshot, the page HTML and
                             network traffic into ./debug for troubleshooting
  MONTHS_AHEAD   how far ahead to look, in months (default 3). The search
                 runs through the END of that month (e.g. Dec 20 -> Mar 31).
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
VALID_MODES = {"check", "resend", "weekly", "test", "discover"}

PACIFIC = ZoneInfo("America/Los_Angeles")   # the calendar's own time zone


def parse_months_ahead(raw):
    try:
        n = int((raw or "").strip())
    except ValueError:
        return 3
    return n if 1 <= n <= 6 else 3


MONTHS_AHEAD = parse_months_ahead(os.environ.get("MONTHS_AHEAD"))
TARGET_WEEKDAY = 6          # Monday=0 ... Sunday=6 (the day you want to book)
MAX_MONTH_CLICKS = 8        # safety stop; her calendar shows about 6 months
ALERT_AFTER_FAILURES = 3    # failed checks in a row before a "broken" alert (~3 hours)
REMIND_EVERY = 24           # then remind every N failed checks (~2 daytimes)
WEEKLY_DAY = 4              # day of the weekly status ping: Monday=0 ... Sunday=6
WEEKLY_HOUR = 12            # ...sent by the first check at or after this Pacific hour
EXPECTED_WEEKLY_CHECKS = 84  # 12 scheduled checks a day x 7 days (see check.yml)

# One-off dates to watch IN ADDITION to every Sunday (YYYY-MM-DD).
# Add or delete dates here. A date that has passed is ignored automatically.
EXTRA_DATE_STRINGS = ["2026-12-29", "2026-12-30"]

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


# Counts the day cells in the month on screen, for the layout check below.
JS_LAYOUT = r"""() => {
    const cells = [...document.querySelectorAll('#datepicker .ui-datepicker-calendar td')]
        .filter(td => /^\d{1,2}$/.test(td.innerText.trim()));
    const isOpen = td => td.getAttribute('data-handler') === 'selectDay';
    const recognized = cells.filter(td =>
        isOpen(td) ||
        td.classList.contains('ui-state-disabled') ||
        td.classList.contains('ui-datepicker-today') ||
        td.classList.contains('ui-datepicker-current-day'));
    return {total: cells.length,
            recognized: recognized.length,
            open: cells.filter(isOpen).length};
}"""


class RateLimited(Exception):
    pass


class LayoutChanged(Exception):
    """The calendar no longer looks the way this script expects."""


# --------------------------------------------------------------------------
# Dates
# --------------------------------------------------------------------------
def add_months(d, n):
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def month_end(d):
    return date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])


def now_pacific():
    return datetime.now(PACIFIC)


def today_pacific():
    return now_pacific().date()


def window(today):
    """From today through the end of the month MONTHS_AHEAD months from today."""
    return today, month_end(add_months(today, MONTHS_AHEAD))


def parse_title(title):
    """'January 2027' -> (2027, 1), or None if it doesn't look like that."""
    parts = title.split()
    if len(parts) == 2 and parts[0] in MONTH_NUMBERS and parts[1].isdigit():
        return int(parts[1]), MONTH_NUMBERS[parts[0]]
    return None


def parse_dates(strings):
    out = set()
    for s in strings:
        try:
            out.add(date.fromisoformat(s))
        except (TypeError, ValueError):
            pass
    return out


def pretty(d):
    return f"{d:%b} {d.day}"


def day_label(d):
    return f"{d:%a %b} {d.day}"


def upcoming_extras(start, end):
    """The one-off extra dates that are still ahead of us."""
    return sorted(d for d in parse_dates(EXTRA_DATE_STRINGS) if start <= d <= end)


def unit(dates):
    """'Sunday' when every date is a Sunday, otherwise the generic 'date'."""
    return "Sunday" if all(d.weekday() == TARGET_WEEKDAY for d in dates) else "date"


def period_line(start, end):
    line = f"Searched today ({pretty(start)}) through {pretty(end)}."
    extras = upcoming_extras(start, end)
    if extras:
        line += " Also watching " + ", ".join(day_label(d) for d in extras) + "."
    return line


# --------------------------------------------------------------------------
# Notifications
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


def send_change_alert(hits, new, gone, start, end):
    """One message covering Sundays that opened and/or disappeared."""
    new_iso = {d.isoformat() for d in new}
    opened, closed = bool(new), bool(gone)
    n = len(hits)

    if opened and not closed:
        title = (f"Massage {unit(hits)} open: {day_label(hits[0])}" if n == 1
                 else f"Massage: {n} {unit(hits)}s open")
        priority = "high"
    elif closed and not opened:
        title = (f"Massage: {day_label(gone[0])} no longer available"
                 if len(gone) == 1
                 else f"Massage: {len(gone)} {unit(gone)}s no longer available")
        priority = "default"
    else:
        title = "Massage: Sundays changed"
        priority = "high"

    lines = []
    if hits:
        if closed:
            lines.append("Open now:" if opened else "Still open:")
        mixed = opened and len(new) < n          # tag NEW only when mixed with old
        for d in hits:
            tag = " (NEW)" if mixed and d.isoformat() in new_iso else ""
            lines.append(day_label(d) + tag)
    else:
        lines.append("Nothing open now." if upcoming_extras(start, end)
                     else "No Sundays open now.")
    if closed:
        lines.append("No longer available:")
        lines.extend(day_label(d) for d in gone)
    lines.append(period_line(start, end))
    if hits:
        lines.append("Tap to book.")
    notify(title, "\n".join(lines), priority)


def send_weekly(hits, start, end, state):
    n = len(hits)
    extras_on = bool(upcoming_extras(start, end))
    if n:
        title = f"Weekly check: {n} {unit(hits)}{'s' if n != 1 else ''} open"
        status = "Open: " + ", ".join(day_label(d) for d in hits) + "."
    elif extras_on:
        title = "Weekly check: nothing open"
        status = "Nothing open."
    else:
        title = "Weekly check: no Sunday open"
        status = "No Sunday open."
    body = "\n".join([
        status,
        period_line(start, end),
        f"Checks this week: {state['week_ok']} ok, {state['week_fail']} failed "
        f"({EXPECTED_WEEKLY_CHECKS} in a full week).",
    ])
    notify(title, body, "low")


# --------------------------------------------------------------------------
# Saved state (state.json is committed back to the repo after each run)
# --------------------------------------------------------------------------
def load_state():
    try:
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    except ValueError:
        state = {}
    state.setdefault("notified", [])      # Sundays we have already announced as open
    state.setdefault("fail_streak", 0)    # failed runs in a row
    state.setdefault("week_ok", 0)        # successful checks since the last weekly ping
    state.setdefault("week_fail", 0)      # failed checks since the last weekly ping
    state.setdefault("last_weekly", "")   # date the last weekly ping was sent
    return state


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
        try:
            days.add(date(int(c["y"]), int(c["m"]) + 1, int(c["d"])))
        except ValueError:
            raise LayoutChanged(f"Unreadable date cell: {c}")
    return days


def check_layout(page, title, month_days):
    """Fail loudly, instead of quietly reporting 'nothing open', if the calendar
    no longer looks the way this script expects. For the month on screen:
      - the heading must be readable ("January 2027")
      - the number of day cells must equal the days in that month
      - every day cell must be recognisably open or closed
      - every open cell must give a readable date in the month shown
    """
    shown = parse_title(title)
    pretty_title = title.replace("\xa0", " ")
    if shown is None:
        raise LayoutChanged(f"Month heading not understood: {pretty_title!r}")
    year, month = shown
    counts = page.evaluate(JS_LAYOUT)
    days_in_month = calendar.monthrange(year, month)[1]

    problems = []
    if counts["total"] != days_in_month:
        problems.append(f"found {counts['total']} day cells, expected {days_in_month}")
    unknown = counts["total"] - counts["recognized"]
    if unknown > 0:
        problems.append(f"{unknown} day cells are neither open nor closed")
    if len(month_days) != counts["open"]:
        problems.append(f"{counts['open']} open cells but "
                        f"{len(month_days)} readable dates")
    if any((d.year, d.month) != shown for d in month_days):
        problems.append("open dates do not match the month shown")
    if problems:
        raise LayoutChanged(f"{pretty_title}: " + "; ".join(problems))


def scan_calendar(page, last_month=None):
    """Walk forward month by month. Stops after `last_month` (a (year, month)
    tuple) is read, or when the next arrow is greyed out."""
    open_days = set()
    months_seen = []
    for _ in range(MAX_MONTH_CLICKS + 1):
        title = page.inner_text(TITLE).strip()
        months_seen.append(title)
        month_days = read_open_days(page)
        check_layout(page, title, month_days)
        open_days |= month_days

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
    extras = parse_dates(EXTRA_DATE_STRINGS)
    return sorted(d for d in open_days
                  if (d.weekday() == TARGET_WEEKDAY or d in extras)
                  and start <= d <= end)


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


def scan_site(last_month):
    """Open the booking page in a headless browser and read the calendar."""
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
            months_seen, open_days = scan_calendar(page, last_month)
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
    return months_seen, open_days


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

    now = now_pacific()
    today = now.date()
    start, end = window(today)
    print(f"Looking at Sundays from {start} to {end}.")
    state = load_state()

    months_seen, open_days = scan_site((end.year, end.month))
    hits = pick_hits(open_days, start, end)
    print(f"Months scanned: {months_seen}")
    print(f"All open days: {sorted(d.isoformat() for d in open_days)}")
    print(f"Open Sundays in window: {[d.isoformat() for d in hits]}")

    if MODE == "discover":
        print("Discover mode: no alerts sent, state unchanged.")
        return

    # Sundays we announced earlier that are still in the future but no longer open.
    # (Dates that are today or already past just expired, so they are not reported.)
    hit_set = set(hits)
    gone = sorted(d for d in parse_dates(state["notified"])
                  if start < d <= end and d not in hit_set)
    # Sundays that are open now but have not been announced yet.
    announced = set() if MODE == "resend" else set(state["notified"])
    new = [d for d in hits if d.isoformat() not in announced]

    if new or gone:
        send_change_alert(hits, new, gone, start, end)
        print(f"Alert sent. Newly open: {[d.isoformat() for d in new]}; "
              f"no longer available: {[d.isoformat() for d in gone]}")
    else:
        print("Nothing changed, no alert sent.")

    # Save before the weekly ping, so a failure there cannot repeat the alert above.
    state["notified"] = [d.isoformat() for d in hits]
    state["fail_streak"] = 0
    state["week_ok"] += 1
    save_state(state)

    due = (today.weekday() == WEEKLY_DAY and now.hour >= WEEKLY_HOUR
           and state["last_weekly"] != today.isoformat())
    if due or MODE == "weekly":
        send_weekly(hits, start, end, state)
        print("Weekly status ping sent.")
        if due:                       # a manual 'weekly' test leaves the counters alone
            state["week_ok"] = 0
            state["week_fail"] = 0
            state["last_weekly"] = today.isoformat()
            save_state(state)


def main():
    try:
        run()
    except Exception as e:
        traceback.print_exc()
        state = load_state()
        streak = state["fail_streak"] + 1
        state["fail_streak"] = streak
        state["week_fail"] += 1
        if streak == ALERT_AFTER_FAILURES or (
                streak > ALERT_AFTER_FAILURES and streak % REMIND_EVERY == 0):
            try:
                start, end = window(today_pacific())
                notify("Massage checker BROKEN",
                       f"{streak} failed checks in a row. {period_line(start, end)}\n"
                       f"{type(e).__name__}: {e}"[:300])
            except Exception:
                pass
        save_state(state)
        sys.exit(1)


if __name__ == "__main__":
    main()

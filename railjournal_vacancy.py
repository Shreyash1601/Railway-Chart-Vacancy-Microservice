
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

__all__ = ["check_vacancy", "get_berths", "VacancyError"]

# Each train has its own page. "Load occupancy" on any other address only redirects there.
SITE_URL = os.getenv("SITE_URL", "https://railjournal.in/Chart_journal/{train}")
IST = timezone(timedelta(hours=5, minutes=30))
AD_RETRIES = 3  # fresh fetches allowed when an advert spoils the screenshot


class VacancyError(Exception):
    """The vacancy result could not be produced. The message says why."""

# Measure the vacant berth panel only (From/To down to the last coach), after removing anything covering it.
CAPTURE_AREA_JS = """() => {
    document.activeElement?.blur();  // no focus outline on the From box
    const parts = [document.querySelector('#cj-view-seats')];
    for (const e of document.querySelectorAll('body *')) {
        const st = getComputedStyle(e);
        const inside = parts.some(p => p.contains(e) || e.contains(p));
        if (st.position === 'fixed' || st.position === 'sticky') {
            if (inside || e.closest('#today-output'))
                e.style.setProperty('position', 'static', 'important');
            else
                e.style.setProperty('visibility', 'hidden', 'important');  // floating ads and banners
        }
        if (parts.some(p => p.contains(e)) && e.scrollHeight > e.clientHeight + 1 &&
            /(auto|scroll|hidden)/.test(st.overflowY)) {
            e.style.setProperty('max-height', 'none', 'important');
            e.style.setProperty('height', 'auto', 'important');
            e.style.setProperty('overflow', 'visible', 'important');
        }
    }
    const boxes = parts.map(p => p.getBoundingClientRect());
    const x = Math.max(0, Math.min(...boxes.map(r => r.left)) + scrollX - 2);
    const y = Math.max(0, Math.min(...boxes.map(r => r.top)) + scrollY - 2);
    return {
        x, y,
        width: Math.max(...boxes.map(r => r.right)) + scrollX + 6 - x,
        height: Math.max(...boxes.map(r => r.bottom)) + scrollY + 6 - y,
    };
}"""


# Name the first advert visible inside the area to be captured, or return null.
# The berth list is only text and buttons, so any frame or picture there is foreign.
FIND_AD_JS = """area => {
    const ads = 'iframe, img, video, embed, object, ins.adsbygoogle, .google-auto-placed, ' +
        '[data-ad-client], [data-ad-slot], [id^="google_ads"], [id^="aswift"], [id^="div-gpt-ad"]';
    for (const e of document.querySelectorAll(ads)) {
        if (!e.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
        const r = e.getBoundingClientRect();
        if (r.width < 20 || r.height < 20) continue;  // tracking pixels and empty slots
        const left = r.left + scrollX, top = r.top + scrollY;
        if (left < area.x + area.width && left + r.width > area.x &&
            top < area.y + area.height && top + r.height > area.y)
            return e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') +
                ` ${Math.round(r.width)}x${Math.round(r.height)}`;
    }
    return null;
}"""


# Read the berths exactly as the "Find seats" list holds them.
READ_BERTHS_JS = """() => {
    const panel = document.querySelector('#cj-view-seats');
    const text = e => e ? e.textContent.trim() : '';
    const number = s => /\\d+/.test(s) ? Number(s.match(/\\d+/)[0]) : null;
    const summary = [...panel.querySelectorAll('p')].find(p => /vacant berth/.test(p.textContent));
    return {
        from: panel.querySelector('select[data-journey="from"]')?.value || null,
        to: panel.querySelector('select[data-journey="to"]')?.value || null,
        total: number(text(summary?.querySelector('strong'))),
        approximate: document.querySelector('#today-output').textContent.includes('Approximate view'),
        coaches: [...panel.querySelectorAll('.cj-seatgroup')].map(group => {
            const head = group.firstElementChild;
            return {
                coach: text(head.querySelector('b')),
                class: text(head.querySelector('b + span')),
                free: number(text(head.lastElementChild)),
                berths: [...group.querySelectorAll('[data-berth-no]')].map(chip => ({
                    berth: number(chip.dataset.berthNo),
                    type: text(chip.querySelector('small')) || null,
                    type_name: chip.title.split(' \u00b7 ')[0] || null,
                })),
            };
        }),
    };
}"""


def _check_counts(data):
    """Compare the berths read with the counts the page prints."""
    warnings = []
    for coach in data["coaches"]:
        if coach["free"] != len(coach["berths"]):
            warnings.append(f"{coach['coach']}: page says {coach['free']} free, {len(coach['berths'])} listed.")
        if any(b["berth"] is None for b in coach["berths"]):
            warnings.append(f"{coach['coach']}: a berth has no number.")
    listed = sum(len(coach["berths"]) for coach in data["coaches"])
    if data["total"] is None:
        warnings.append("The page shows no total.")
    elif data["total"] != listed:
        warnings.append(f"Total says {data['total']}, {listed} berths listed.")
    return warnings


class _AdInShot(VacancyError):
    """An advert got into the screenshot, so it was thrown away."""


def _parse_date(value):
    """Accept a date object, "YYYY-MM-DD" or "DD-MM-YYYY"."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for pattern in ("%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(value).strip(), pattern).date()
        except ValueError:
            pass
    raise ValueError(f"Date must be YYYY-MM-DD or DD-MM-YYYY, not {value!r}.")


def check_vacancy(train_number, boarding_date, station_code, berth_class=None, *,
                  output_dir=".", timeout_s=120, verbose=False):
    """
    Screenshot the vacant berths of a train and return the image's full path.

    train_number   5-digit train number
    boarding_date  date object, "YYYY-MM-DD" or "DD-MM-YYYY"
    station_code   boarding station code, e.g. "KSG"
    berth_class    optional class such as "SL" or "3A"; all classes if omitted
    output_dir     folder for the image (created if needed)
    timeout_s      maximum time for the whole run, retries included
    verbose        print progress

    An image with an advert in it is discarded and the chart fetched again, up to AD_RETRIES times.
    Raises ValueError for bad input and VacancyError if no clean image could be made.
    """
    deadline = time.monotonic() + timeout_s
    for retry in range(AD_RETRIES + 1):
        try:
            return _search(train_number, boarding_date, station_code, berth_class, _screenshot,
                           output_dir, deadline - time.monotonic(), verbose)
        except _AdInShot as ad:
            if verbose:
                print(f"rejected: {ad}")
            if retry == AD_RETRIES:
                raise VacancyError(f"An advert was still in the screenshot after {AD_RETRIES} retries ({ad}).")
            if verbose:
                print(f"retry {retry + 1} of {AD_RETRIES}")


def get_berths(train_number, boarding_date, station_code, berth_class=None, *,
               output_dir=".", timeout_s=120, verbose=False):
    """
    Return the vacant berths as a dict, read directly from the page.

    Takes the same arguments as check_vacancy(); output_dir only receives error dumps.
    Keys: from, to, total, approximate, coaches [{coach, class, free,
    berths [{berth, type, type_name}]}], verified, warnings.
    "verified" is True only if the berths listed match the counts the page prints.
    """
    return _search(train_number, boarding_date, station_code, berth_class, _read_berths,
                   output_dir, timeout_s, verbose)


def _screenshot(page, shot):
    area = page.evaluate(CAPTURE_AREA_JS)
    ad = page.evaluate(FIND_AD_JS, area)
    if not ad:
        page.screenshot(path=shot, full_page=True, clip=area, timeout=5_000)
        ad = page.evaluate(FIND_AD_JS, area)  # one may have loaded while the picture was taken
    if ad:
        shot.unlink(missing_ok=True)
        raise _AdInShot(f"advert in the picture: {ad}")
    return str(shot.resolve())


def _read_berths(page, shot):
    data = page.evaluate(READ_BERTHS_JS)
    data["warnings"] = _check_counts(data)
    data["verified"] = not data["warnings"]
    return data


def _search(train_number, boarding_date, station_code, berth_class, collect,
            output_dir, timeout_s, verbose):
    """Open the chart, filter it, and hand the loaded page to collect()."""
    train = str(train_number).strip()
    station = str(station_code).strip().upper()
    berth_class = (berth_class or "").strip().upper()
    if not re.fullmatch(r"\d{5}", train):
        raise ValueError("The train number must be 5 digits.")
    if not re.fullmatch(r"[A-Z0-9]{1,6}", station):
        raise ValueError(f"Not a station code: {station_code!r}")

    journey = _parse_date(boarding_date)
    today = datetime.now(IST).date()
    if abs((journey - today).days) > 1:
        raise ValueError("The site only shows charts for yesterday, today or tomorrow (IST).")

    log = print if verbose else (lambda *args: None)
    started = time.monotonic()
    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=True)
    shot = folder / f"vacancy_{train}_{station}_{berth_class or 'ALL'}_{journey}_{stamp}.png"

    url = SITE_URL.format(train=train)
    if journey != today:
        url += f"?date={journey}"

    def time_left(cap_s=timeout_s):
        """Milliseconds the next step may use, within the overall limit."""
        left = started + timeout_s - 6 - time.monotonic()  # 6s kept for saving
        if left <= 0:
            raise VacancyError("The time limit was reached.")
        return int(min(left, cap_s) * 1000)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)  # no window is ever shown
        page = None
        try:
            page = browser.new_context(
                viewport={"width": 1366, "height": 900}, locale="en-IN", timezone_id="Asia/Kolkata",
                device_scale_factor=2  # sharp text in the screenshot
            ).new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=time_left(60))
            form = page.locator("#today-form")
            train_box = form.locator('input[name="train"]')
            date_box = form.locator('input[name="date"]')
            station_list = form.locator('select[name="station"]')
            wanted = station_list.locator(f'option[value="{station}"]')
            output = page.locator("#today-output")

            if train_box.input_value(timeout=time_left(20)) != train:
                train_box.fill(train, timeout=time_left(10))
            date_box.fill(journey.isoformat(), timeout=time_left(10))
            log(f"train: {train}\ndate: {journey}")

            # The site fills the station dropdown once it has this train's timetable.
            try:
                wanted.wait_for(state="attached", timeout=time_left(30))
            except PlaywrightTimeout:
                listed = station_list.locator("option").all_inner_texts()
                raise VacancyError(f"{station} is not in the station list. It shows: {', '.join(listed) or 'nothing'}")
            station_list.select_option(station, timeout=time_left(10))
            log(f"station: {' '.join(wanted.inner_text().split())}")

            load_button = form.locator('button[type="submit"]')
            try:
                load_button.click(timeout=time_left(8))
            except PlaywrightTimeout:  # an advert is covering the button
                load_button.dispatch_event("click")
            log("clicked: Load occupancy")

            # Finished when there is a chart, an error message, or a totals-only table.
            result = output.locator(".cj-result")
            failure = output.locator('[role="alert"]')
            totals_only = output.locator('div.panel[role="status"]')
            result.or_(failure).or_(totals_only).first.wait_for(timeout=time_left(75))
            if failure.count():
                raise VacancyError(f"The site says: {failure.first.inner_text()}")
            if totals_only.count():
                raise VacancyError("The site only has class totals for this train now, with no berth numbers.")
            log("result: loaded")

            # "Find seats" lists the vacant berths coach by coach.
            page.locator('#today-output [data-view="seats"]').dispatch_event("click", timeout=time_left(10))
            if berth_class:
                chip = page.locator(f'#today-output [data-occ-class="{berth_class}"]')
                if chip.count():
                    chip.dispatch_event("click", timeout=time_left(10))
                else:  # no buttons when the chart has only one class
                    buttons = page.locator("#today-output [data-occ-class]").count()
                    shown = page.locator("#cj-view-seats .cj-seatgroup b + span").all_inner_texts()
                    if buttons or set(shown) - {berth_class}:
                        raise VacancyError(f"This train's chart has no {berth_class} class to filter by.")
            journey_from = page.locator('#cj-view-seats select[data-journey="from"]')
            if journey_from.locator(f'option[value="{station}"]').count():
                journey_from.select_option(station, timeout=time_left(10))
            page.wait_for_timeout(1000)  # let the list redraw

            collected = collect(page, shot)
            log(f"done in {time.monotonic() - started:.0f}s")
            return collected
        except _AdInShot:
            raise  # check_vacancy() retries these
        except Exception as err:
            message = str(err).splitlines()[0] if str(err) else type(err).__name__
            try:  # keep what the hidden browser saw, since nobody can watch it
                page.screenshot(path=folder / f"error_{stamp}.png", full_page=True, timeout=5_000)
                (folder / f"error_{stamp}.html").write_text(page.content(), encoding="utf-8")
                message += f" (see error_{stamp}.png and .html in {folder.resolve()})"
            except Exception:
                pass
            raise VacancyError(message) from err
        finally:
            browser.close()


def main():
    if len(sys.argv) not in (4, 5):
        sys.exit("Usage: python railjournal_vacancy.py <train_number> <date> <station_code> [class]")
    try:
        print(check_vacancy(*sys.argv[1:], verbose=True))
    except (ValueError, VacancyError) as err:
        sys.exit(f"Failed: {err}")


if __name__ == "__main__":
    main()


import logging
import os
import secrets
import shutil
import tempfile
import threading
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from playwright.sync_api import sync_playwright
from pydantic import BaseModel

from railjournal_vacancy import IST, SITE_URL, VacancyError, get_berths

API_KEY = os.getenv("SERVICE_API_KEY")
DEBUG = os.getenv("DEBUG_ERRORS") == "1"  # turn on only while fixing a problem
log = logging.getLogger("uvicorn.error")   # shows up in the server log
TYPE_NAMES = {"L": "Lower", "M": "Middle", "U": "Upper", "R": "Side lower", "P": "Side upper"}

app = FastAPI(title="Vacant Berth Service", version="1.0")
browser_slot = threading.Lock()  # one hidden browser at a time


class VacancyRequest(BaseModel):
    train_number: str
    date: str  # train start date, YYYY-MM-DD
    station_code: str
    berth_class: Optional[str] = None


def fail(status, message):
    raise HTTPException(status_code=status, detail=message)


def reason(error):
    """The error itself, for the log and for DEBUG_ERRORS replies."""
    return f"{type(error).__name__}: {error}"[:800]


@app.get("/")
def home():
    return {"service": "Vacant Berth Service", "docs": "/docs"}


@app.get("/health/browser")
def browser_health():
    """Can this server start Chromium and open the chart site? Only with DEBUG_ERRORS=1."""
    if not DEBUG:
        fail(404, "Not Found")
    step = "start Chromium"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            step = "open the chart site"
            page = browser.new_page()
            response = page.goto(SITE_URL.format(train="12182"), wait_until="domcontentloaded", timeout=60_000)
            found = {"site_status": response.status if response else None, "page_title": page.title(),
                     "form_found": page.locator("#today-form").count() > 0}
            browser.close()
    except Exception as error:
        log.exception("Browser check failed")
        return {"ok": False, "failed_at": step, "error": reason(error)}
    return {"ok": found["form_found"], **found}


@app.get("/health")
def health():
    return {"status": "ok"}


# A plain "def" endpoint runs in a worker thread, which Playwright's sync API needs.
@app.post("/vacancy")
def vacancy(request: VacancyRequest, x_api_key: Optional[str] = Header(None)):
    if API_KEY and not secrets.compare_digest((x_api_key or "").encode(), API_KEY.encode()):
        fail(401, "Missing or wrong X-API-Key.")

    station = request.station_code.strip().upper()
    berth_class = (request.berth_class or "").strip().upper()
    berth_class = None if berth_class in ("", "ALL") else berth_class

    if not browser_slot.acquire(timeout=10):
        fail(429, "Another search is running. Try again shortly.")

    folder = tempfile.mkdtemp(prefix="vacancy_")
    try:
        result = get_berths(request.train_number, request.date, station, berth_class,
                            output_dir=folder)
    except ValueError as error:
        fail(422, str(error))
    except VacancyError as error:
        text = str(error).split(" (see ")[0]  # leave out local file paths
        if "not in the station list" in text or "class to filter" in text:
            fail(404, text)
        log.warning("Search failed: %s", error)
        fail(502, text if DEBUG else "Could not get the chart. It may not be prepared yet.")
    except Exception as error:  # e.g. Chromium not installed
        log.exception("Unexpected error")
        fail(500, reason(error) if DEBUG else "Internal error. See the server log.")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        browser_slot.release()

    return {
        "train_number": request.train_number.strip(),
        "journey_date": request.date.strip(),
        "from_station": result["from"] or station,
        "to_station": result["to"],
        "berth_class": berth_class or "ALL",
        "total_vacant": result["total"],
        "coaches": [
            {
                "coach": coach["coach"],
                "class": coach["class"],
                "vacant": coach["free"],
                "berths": [
                    {"number": b["berth"], "type": b["type"],
                     # the page repeats the bare code when it has no name for it
                     "type_name": TYPE_NAMES.get(b["type"], b["type_name"])}
                    for b in coach["berths"]
                ],
            }
            for coach in result["coaches"]
        ],
        "verified": result["verified"],
        "warnings": result["warnings"],
        "source": "railjournal.in (approximate view)" if result["approximate"] else "railjournal.in",
        "retrieved_at": datetime.now(IST).isoformat(timespec="seconds"),
    }

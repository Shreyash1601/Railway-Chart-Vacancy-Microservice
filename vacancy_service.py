
import os
import secrets
import shutil
import tempfile
import threading
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from railjournal_vacancy import IST, VacancyError, get_berths

API_KEY = os.getenv("SERVICE_API_KEY")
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
        fail(502, "Could not get the chart. It may not be prepared yet.")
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

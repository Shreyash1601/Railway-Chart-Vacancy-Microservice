# Railway Chart Vacancy Microservice

A small HTTP service that returns the vacant berths of an Indian Railways train as JSON, once the reservation chart is prepared.

Give it a train number, the train's start date and your boarding station. It opens the chart on [railjournal.in](https://railjournal.in/Chart_journal) in a headless browser, reads the vacant berths from the page and returns them coach by coach.

> This is an unofficial project. It is not affiliated with IRCTC, Indian Railways or railjournal.in. Always confirm a berth with the travelling ticket examiner (TTE).

## Features

- `POST /vacancy` returns coaches, berth numbers and berth types
- Optional filter by class (`SL`, `3A`, `2A` and so on)
- Reads the page text directly, with no OCR
- Cross-checks the berths read against the totals shown on the page
- Optional API key
- Can also be used as a Python module, including saving a screenshot of the berth list

## How it works

```
Client ──POST /vacancy──> vacancy_service.py ──> railjournal_vacancy.py ──> headless Chromium ──> railjournal.in
       <─────JSON──────── (validate, lock)       (fill form, read page)
```

| File | Purpose |
| --- | --- |
| `vacancy_service.py` | FastAPI app: endpoints, API key check, error codes, JSON output |
| `railjournal_vacancy.py` | Browser automation: fills the form, reads the berths, takes screenshots |
| `requirements.txt` | Python dependencies |

## Installation

Requires Python 3.9 or later.

```bash
git clone -b master https://github.com/Shreyash1601/Railway-Chart-Vacancy-Microservice.git
cd Railway-Chart-Vacancy-Microservice

python -m venv venv
source venv/bin/activate          # Windows PowerShell: .\venv\Scripts\Activate.ps1

pip install -r requirements.txt
playwright install chromium       # on a bare Linux server: playwright install --with-deps chromium
```

## Running the service

```bash
uvicorn vacancy_service:app --port 8100
```

Interactive API documentation is then available at <http://127.0.0.1:8100/docs>.

### Configuration

| Environment variable | Required | Description |
| --- | --- | --- |
| `SERVICE_API_KEY` | No | If set, requests to `/vacancy` must send this value in the `X-API-Key` header |
| `SITE_URL` | No | Chart page address, with `{train}` as the placeholder for the train number |

## API

### `GET /health`

Returns `{"status": "ok"}`. It confirms that the server is running, not that the chart site is reachable.

### `POST /vacancy`

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `train_number` | string | Yes | 5-digit train number |
| `date` | string | Yes | Date the train **starts**, `YYYY-MM-DD` or `DD-MM-YYYY`. Only yesterday, today or tomorrow (IST) |
| `station_code` | string | Yes | Boarding station code, for example `KSG` |
| `berth_class` | string | No | Class to filter by. Omit or send `ALL` for every class |

**curl** (replace the date with a current one):

```bash
curl -X POST http://127.0.0.1:8100/vacancy \
  -H "Content-Type: application/json" \
  -d '{"train_number":"12182","date":"2026-12-22","station_code":"KSG","berth_class":"SL"}'
```

**PowerShell:**

```powershell
$body = @{ train_number="12182"; date="2026-12-22"; station_code="KSG"; berth_class="SL" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8100/vacancy -ContentType "application/json" -Body $body |
  ConvertTo-Json -Depth 6
```

If you set `SERVICE_API_KEY`, add the `X-API-Key` header to these requests.

**Example response** (illustrative values):

```json
{
  "train_number": "12182",
  "journey_date": "2026-12-22",
  "from_station": "KSG",
  "to_station": "JBP",
  "berth_class": "SL",
  "total_vacant": 2,
  "coaches": [
    {
      "coach": "S1",
      "class": "SL",
      "vacant": 2,
      "berths": [
        { "number": 7, "type": "R", "type_name": "Side lower" },
        { "number": 14, "type": "U", "type_name": "Upper" }
      ]
    }
  ],
  "verified": true,
  "warnings": [],
  "source": "railjournal.in",
  "retrieved_at": "2026-12-22T19:30:00+05:30"
}
```

- The berths listed are vacant for the whole journey from `from_station` to `to_station`.
- `verified` is `true` when the berths read match the totals on the page. It does not guarantee that the site's data is correct.
- `source` reads `railjournal.in (approximate view)` when the site shows an approximate chart.

Berth types: `L` Lower, `M` Middle, `U` Upper, `R` Side lower, `P` Side upper.

### Error codes

| Code | Meaning |
| --- | --- |
| 401 | Missing or wrong API key |
| 404 | Station not on the train's list, or class not on its chart |
| 422 | Invalid input |
| 429 | Another search is still running; try again shortly |
| 502 | Chart unavailable: not yet prepared, timed out or the site changed |
| 500 | Unexpected server error, for example Chromium is not installed |

## Using it as a Python module

```python
from railjournal_vacancy import VacancyError, check_vacancy, get_berths

# Dates must be yesterday, today or tomorrow (IST)
data = get_berths("12182", "2026-12-22", "KSG", "SL")      # dict of coaches and berths
image = check_vacancy("12182", "2026-12-22", "KSG", "SL")  # path of a PNG screenshot
```

Both raise `ValueError` for invalid input and `VacancyError` if the chart cannot be read. The default time limit is 120 seconds.

If an advertisement is detected in a screenshot, `check_vacancy` discards it and fetches the chart again, up to 3 retries within the same time limit.

To save a screenshot from the command line:

```bash
python railjournal_vacancy.py 12182 2026-12-22 KSG SL
```

## Troubleshooting

For a `502`, run the same search from the command line. On failure it saves `error_<timestamp>.png` and `.html`, showing what the browser saw. The service itself deletes these files after each request.

## Limitations

- Depends on the structure of railjournal.in; a change to the site can break it
- One search at a time per server process
- No caching; only ad-spoiled screenshots are retried
- On a single-class train with no vacant berths, asking for a different class may return zero instead of 404
- Set an API key and use HTTPS before exposing the service beyond your own machine

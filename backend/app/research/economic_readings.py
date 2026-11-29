"""Fixed public series for recent official observations."""

import csv
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
import re

import httpx
from pydantic import BaseModel

from ..gateway import GATEWAY

BLS_SERIES = {
    "CPI": ("CUSR0000SA0", "US CPI-U, seasonally adjusted", "index"),
    "Employment Situation": ("LNS14000000", "US unemployment rate, seasonally adjusted", "%"),
}
FRED_SERIES = {
    "Personal Income and Outlays / PCE": [
        ("PCEPI", "BEA PCE price index, seasonally adjusted", "index (2017=100)"),
    ],
    "GDP": [("GDPC1", "BEA real GDP, seasonally adjusted annual rate", "billions of chained 2017 USD")],
    "FOMC decision": [
        ("DFEDTARL", "Federal funds target range lower limit", "%"),
        ("DFEDTARU", "Federal funds target range upper limit", "%"),
    ],
}


class EconomicReading(BaseModel):
    label: str
    unit: str
    period: str
    actual: Decimal
    previous: Decimal | None
    previous_period: str | None
    forecast: Decimal | None = None
    source: str
    checked_at: datetime


def _reading(label: str, unit: str, source: str, rows: dict[str, Decimal]) -> EconomicReading | None:
    if not rows:
        return None
    periods = sorted(rows, reverse=True)
    latest, previous = periods[0], periods[1] if len(periods) > 1 else None
    return EconomicReading(
        label=label, unit=unit, period=latest, actual=rows[latest],
        previous=rows.get(previous) if previous else None, previous_period=previous,
        source=source, checked_at=datetime.now(UTC),
    )


async def official_readings(event_type: str, today: date) -> list[EconomicReading]:
    if event_type in BLS_SERIES:
        reading = await bls_reading(event_type)
        return [reading] if reading else []
    specs = FRED_SERIES.get(event_type)
    if not specs:
        return []
    params = {"id": ",".join(series for series, _, _ in specs), "cosd": f"{today.year - 1}-01-01",
              "coed": today.isoformat()}
    async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
        response = await GATEWAY.get(client, "series", "https://fred.stlouisfed.org/graph/fredgraph.csv", params=params)
        response.raise_for_status()
    dated = {}
    for row in csv.DictReader(response.text.splitlines()):
        stamp = row.get("observation_date", row.get("DATE", ""))
        try:
            if not stamp or date.fromisoformat(stamp) > today:
                continue
        except ValueError:
            continue
        dated[stamp] = row
    readings = []
    for series, label, unit in specs:
        rows = {}
        for stamp, row in dated.items():
            try:
                value = Decimal(row.get(series) or ".")
            except InvalidOperation:
                continue
            if value.is_finite():
                rows[stamp] = value
        if reading := _reading(label, unit, f"https://fred.stlouisfed.org/series/{series}", rows):
            readings.append(reading)
    return readings


async def bls_reading(event_type: str) -> EconomicReading | None:
    if event_type not in BLS_SERIES:
        return None
    series, label, unit = BLS_SERIES[event_type]
    url = f"https://api.bls.gov/publicAPI/v2/timeseries/data/{series}"
    async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
        response = await GATEWAY.get(client, "series", url)
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or payload.get("status") != "REQUEST_SUCCEEDED":
        return None
    rows = {}
    results = payload.get("Results")
    entries = results.get("series") if isinstance(results, dict) else None
    for item in entries if isinstance(entries, list) else []:
        if not isinstance(item, dict) or item.get("seriesID") != series:
            continue
        data = item.get("data")
        for row in data if isinstance(data, list) else []:
            if not isinstance(row, dict):
                continue
            year, month = str(row.get("year", "")), str(row.get("period", ""))
            if not re.fullmatch(r"20\d{2}", year) or not re.fullmatch(r"M(?:0[1-9]|1[0-2])", month):
                continue
            try:
                value = Decimal(str(row.get("value")))
            except InvalidOperation:
                continue
            if value.is_finite():
                rows[f"{year}-{month[1:]}"] = value
    return _reading(label, unit, f"https://data.bls.gov/timeseries/{series}", rows)

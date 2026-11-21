"""Structured SEC metadata and manually sourced documents and market data."""

from datetime import date, datetime, time
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .records import ENTITY, bar, day, document, today_utc

SEC_URL = f"https://data.sec.gov/submissions/CIK{ENTITY['cik']}.json"
ALPHA_URL = "https://www.alphavantage.co/query"
ALPHA_PUBLIC_URL = (
    ALPHA_URL + "?function=TIME_SERIES_DAILY&symbol=MDLN&outputsize=compact&datatype=json"
)
ALPHA_TERMS = "https://www.alphavantage.co/terms_of_service/"
FAIR_ACCESS = "https://www.sec.gov/about/developer-resources#fair-access"
SEC_CATEGORIES = {
    "8-K": "other", "10-K": "earnings", "10-Q": "earnings", "424B3": "capital", "424B4": "capital",
    "424B5": "capital", "S-1": "capital", "S-3": "capital", "FWP": "capital", "SC 13D": "capital",
    "SC 13G": "capital", "SCHEDULE 13D": "capital", "SCHEDULE 13G": "capital",
}


class SourceError(Exception):
    """A safe message suitable for a local report."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_sec(reserve_request, opener=None):
    identity = os.environ.get("SEC_USER_AGENT", "").strip()
    if not re.fullmatch(r"[ -~]+ [^\s@]+@[^\s@]+\.[^\s@]+", identity):
        raise SourceError("Configure SEC_USER_AGENT with an organization or name and a genuine contact email.")
    request = Request(SEC_URL, headers={"User-Agent": identity, "Accept": "application/json"})
    reserve_request()
    client = opener or build_opener(NoRedirect())
    try:
        with client.open(request, timeout=15) as response:
            if response.headers.get_content_type() != "application/json":
                raise SourceError("SEC did not return JSON.")
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise SourceError("SEC response exceeds the size limit.")
            return json.loads(raw), today_utc()
    except HTTPError as error:
        raise SourceError(f"SEC HTTP {error.code}. Collection stopped for this source.") from error
    except (URLError, TimeoutError, ValueError) as error:
        raise SourceError("SEC request failed or returned invalid JSON.") from error


def load_windows_dpapi_secret(path):
    """Decrypt a ConvertFrom-SecureString file for the current Windows account."""
    path = Path(path)
    if not path.is_file():
        raise SourceError("The encrypted Alpha Vantage key file was not found.")
    try:
        encrypted = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, UnicodeError, ValueError) as error:
        raise SourceError("The encrypted Alpha Vantage key file is invalid.") from error

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    in_buffer = (ctypes.c_ubyte * len(encrypted)).from_buffer_copy(encrypted)
    in_blob = DataBlob(len(encrypted), in_buffer)
    out_blob = DataBlob()
    try:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(DataBlob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob),
        ]
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        if not crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 1, ctypes.byref(out_blob)
        ):
            raise OSError(ctypes.get_last_error())
        raw = ctypes.string_at(out_blob.data, out_blob.size)
        secret = raw.decode("utf-16-le").rstrip("\x00").strip()
    except (AttributeError, OSError, UnicodeError) as error:
        raise SourceError("The encrypted Alpha Vantage key could not be decrypted for this Windows account.") from error
    finally:
        if out_blob.data:
            kernel32.LocalFree(out_blob.data)
    if not re.fullmatch(r"[A-Za-z0-9]+", secret):
        raise SourceError("The decrypted Alpha Vantage key has an unexpected format.")
    return secret


def fetch_alpha_vantage(key_path, opener=None, decrypt=None):
    """Fetch one compact daily MDLN series without persisting or reporting the API key."""
    secret = (decrypt or load_windows_dpapi_secret)(key_path)
    query = urlencode({
        "function": "TIME_SERIES_DAILY", "symbol": ENTITY["ticker"],
        "outputsize": "compact", "datatype": "json", "apikey": secret,
    })
    request = Request(f"{ALPHA_URL}?{query}", headers={"Accept": "application/json"})
    client = opener or build_opener(NoRedirect())
    try:
        with client.open(request, timeout=20) as response:
            if response.headers.get_content_type() != "application/json":
                raise SourceError("Alpha Vantage did not return JSON.")
            raw = response.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise SourceError("Alpha Vantage response exceeds the size limit.")
            payload = json.loads(raw)
    except HTTPError as error:
        raise SourceError(f"Alpha Vantage HTTP {error.code}. Collection stopped for this source.") from error
    except (URLError, TimeoutError, ValueError) as error:
        raise SourceError("Alpha Vantage request failed or returned invalid JSON.") from error
    if any(key in payload for key in ("Error Message", "Information", "Note")):
        raise SourceError("Alpha Vantage rejected or limited the daily-series request.")
    metadata = payload.get("Meta Data", {})
    series = payload.get("Time Series (Daily)")
    if metadata.get("2. Symbol") != ENTITY["ticker"] or not isinstance(series, dict) or not series:
        raise SourceError("Alpha Vantage did not return a valid MDLN daily series.")
    if len(series) > 100:
        raise SourceError("Alpha Vantage returned more rows than the requested compact series.")
    retrieved_at = today_utc()
    market_tz = ZoneInfo("America/New_York")
    rows = []
    for session, values in sorted(series.items()):
        session = day(session)
        if not isinstance(values, dict) or not re.fullmatch(r"\d+", str(values.get("5. volume", ""))):
            raise SourceError("Alpha Vantage returned an invalid daily bar.")
        event_at = datetime.combine(date.fromisoformat(session), time(16), market_tz).isoformat()
        try:
            rows.append(bar({
                "session": session, "event_at": event_at, "available_at": retrieved_at,
                "provider": "Alpha Vantage", "publisher": "Alpha Vantage",
                "url": ALPHA_PUBLIC_URL,
                "license": (
                    "Local personal, private, non-commercial research use under Alpha Vantage terms; "
                    f"no redistribution. {ALPHA_TERMS}"
                ),
                "currency": "USD", "adjustment": "as_traded",
                "open": values.get("1. open"), "high": values.get("2. high"),
                "low": values.get("3. low"), "close": values.get("4. close"),
                "volume": int(values["5. volume"]),
                "notes": "Compact daily OHLCV series; availability is the verified retrieval time.",
            }, retrieved_at, "alpha_vantage"))
        except (TypeError, ValueError, KeyError) as error:
            raise SourceError("Alpha Vantage returned an invalid daily bar.") from error
    return rows, retrieved_at


def sec_documents(payload, retrieved_at, start):
    if str(payload["cik"]).zfill(10) != ENTITY["cik"]:
        raise ValueError("SEC file does not belong to Medline")
    filings = payload["filings"]
    recent = filings["recent"]
    keys = ("accessionNumber", "form", "primaryDocument", "filingDate", "reportDate", "acceptanceDateTime")
    columns = [recent[key] for key in keys]
    if any(not isinstance(column, list) for column in columns):
        raise ValueError("Expected column arrays in SEC submissions")
    rows = []
    for accession, form, filename, filed, event, accepted in zip(*columns, strict=True):
        if day(filed) < start:
            continue
        category = SEC_CATEGORIES.get(form.removesuffix("/A"))
        if category is None:
            continue
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession) or not re.fullmatch(r"[\w.-]+\.html?", filename, re.ASCII):
            raise ValueError("Unexpected SEC accession or primary document filename")
        identifier = f"sec:{accession}"
        rows.append(document({
            "id": identifier, "origin": identifier, "publisher": "SEC EDGAR",
            "url": f"https://www.sec.gov/Archives/edgar/data/{int(ENTITY['cik'])}/{accession.replace('-', '')}/{filename}",
            "published_at": accepted or None, "published_date": filed, "event_date": event or None,
            "license": f"Public filing metadata under SEC Fair Access. {FAIR_ACCESS}",
            "category": category, "verification": "primary_source", "source_type": "filing",
            "claim": f"EDGAR recorded Medline Form {form}, accession {accession}.",
            "notes": "Registry metadata. The document's substantive assertions require human review.",
        }, retrieved_at, "sec"))
    archived_overlap = any(day(item["filingTo"]) >= start for item in filings.get("files", []))
    return rows, archived_overlap


def manual_rows(path, retrieved_at):
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or set(payload) - {"documents", "prices"}:
        raise ValueError("Expected a JSON object containing documents and/or prices")
    documents = payload.get("documents")
    prices = payload.get("prices")
    if any(value is not None and not isinstance(value, list) for value in (documents, prices)):
        raise ValueError("Documents and prices must be JSON arrays")
    rows = [document(row, retrieved_at, "documents_manual") for row in documents or []]
    rows.extend(bar(row, retrieved_at) for row in prices or [])
    return rows, {key for key, value in (("documents_manual", documents), ("market_manual", prices))
                  if value is not None}

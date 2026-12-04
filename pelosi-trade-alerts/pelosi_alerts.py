#!/usr/bin/env python3
"""Poll the House Clerk for new Periodic Transaction Reports (PTRs) filed by a
member of Congress (Nancy Pelosi by default), parse the trades out of each new
report, send alerts and log every trade to a CSV file.

Sources (both are the official House Clerk site, which every third-party
tracker scrapes):

* Member search form: FinancialDisclosure/ViewMemberSearchResult. It lists
  a filing as soon as the Clerk posts it, so it is polled first.
* Yearly index ZIP: public_disc/financial-pdfs/<YEAR>FD.zip. It carries
  filing dates but can lag the search form, so it is the fallback and is
  used to fill in dates.

Each new PTR PDF (public_disc/ptr-pdfs/<YEAR>/<DocID>.pdf) is downloaded and
its transactions table parsed. Alerts go to any of: ntfy.sh push, email
(SMTP) or a Discord/Slack webhook, configured with environment variables
(see README.md).

Run once (e.g. from cron) or keep it running with --loop SECONDS.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import logging
import os
import re
import smtplib
import sys
import time
import zipfile
from dataclasses import asdict, dataclass, field
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Iterable
from xml.etree import ElementTree

import requests

BASE_URL = "https://disclosures-clerk.house.gov"
SEARCH_URL = f"{BASE_URL}/FinancialDisclosure/ViewMemberSearchResult"
INDEX_ZIP_URL = f"{BASE_URL}/public_disc/financial-pdfs/{{year}}FD.zip"
PTR_PDF_URL = f"{BASE_URL}/public_disc/ptr-pdfs/{{year}}/{{doc_id}}.pdf"

USER_AGENT = "ptr-alerts/1.0 (personal disclosure monitor)"
HTTP_TIMEOUT = 30

log = logging.getLogger("pelosi_alerts")


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class Filing:
    doc_id: str
    year: int
    last: str
    first: str = ""
    filing_type: str = "P"  # P = Periodic Transaction Report
    filing_date: str = ""   # MM/DD/YYYY as the Clerk writes it
    state_district: str = ""
    label: str = ""         # e.g. "PTR Original", "PTR Amendment"

    @property
    def pdf_url(self) -> str:
        return PTR_PDF_URL.format(year=self.year, doc_id=self.doc_id)


@dataclass
class Trade:
    owner: str = ""          # SP (spouse), JT (joint), DC (dependent child) or "" (self)
    asset: str = ""
    ticker: str = ""
    asset_type: str = ""     # ST stock, OP option, ...
    tx_type: str = ""        # P, S, S (partial), E
    tx_date: str = ""
    notified_date: str = ""
    amount: str = ""
    filing_status: str = ""
    subholding_of: str = ""
    description: str = ""
    comments: str = ""
    option: dict = field(default_factory=dict)

    @property
    def action(self) -> str:
        return {
            "P": "BUY",
            "S": "SELL",
            "S (partial)": "SELL (partial)",
            "E": "EXCHANGE",
        }.get(self.tx_type, self.tx_type)

    @property
    def owner_name(self) -> str:
        return {"SP": "Spouse", "JT": "Joint", "DC": "Dependent child"}.get(
            self.owner, "Self"
        )


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def make_session() -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


# --------------------------------------------------------------------------
# Source 1: member search form (fastest)
# --------------------------------------------------------------------------

class _TableParser(HTMLParser):
    """Collect each <tr> as a list of (cell text, [hrefs])."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[tuple[str, list[str]]]] = []
        self._row: list[tuple[str, list[str]]] | None = None
        self._cell_text: list[str] | None = None
        self._cell_links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell_text, self._cell_links = [], []
        elif tag == "a" and self._cell_text is not None:
            href = dict(attrs).get("href")
            if href:
                self._cell_links.append(href)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._row is not None and self._cell_text is not None:
            text = " ".join("".join(self._cell_text).split())
            self._row.append((text, self._cell_links))
            self._cell_text = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell_text is not None:
            self._cell_text.append(data)


_PTR_HREF = re.compile(r"ptr-pdfs/(\d{4})/(\d+)\.pdf", re.I)


def parse_search_results(page: str, last: str, first: str = "") -> list[Filing]:
    """Parse the HTML table the member search form returns."""
    parser = _TableParser()
    parser.feed(page)
    filings = []
    for row in parser.rows:
        links = [href for _, hrefs in row for href in hrefs]
        match = next((m for m in map(_PTR_HREF.search, links) if m), None)
        if not match:
            continue  # annual reports, extensions, header rows
        name = row[0][0]
        if last.lower() not in name.lower():
            continue
        if first and first.lower() not in name.lower():
            continue
        cells = [text for text, _ in row]
        filings.append(
            Filing(
                doc_id=match.group(2),
                year=int(match.group(1)),
                last=last,
                first=first,
                state_district=cells[1] if len(cells) > 1 else "",
                label=cells[3] if len(cells) > 3 else "",
            )
        )
    return filings


def fetch_search_filings(session, last: str, first: str, year: int) -> list[Filing]:
    resp = session.post(
        SEARCH_URL,
        data={"LastName": last, "FilingYear": str(year), "State": "", "District": ""},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    return parse_search_results(resp.text, last, first)


# --------------------------------------------------------------------------
# Source 2: yearly index ZIP (has filing dates)
# --------------------------------------------------------------------------

def parse_index_xml(xml_bytes: bytes, last: str, first: str = "") -> list[Filing]:
    root = ElementTree.fromstring(xml_bytes)
    filings = []
    for member in root.iter("Member"):
        get = lambda tag: (member.findtext(tag) or "").strip()  # noqa: E731
        if get("Last").lower() != last.lower():
            continue
        if first and not get("First").lower().startswith(first.lower()):
            continue
        if get("FilingType") != "P":
            continue
        filings.append(
            Filing(
                doc_id=get("DocID"),
                year=int(get("Year") or 0),
                last=get("Last"),
                first=get("First"),
                filing_type="P",
                filing_date=get("FilingDate"),
                state_district=get("StateDst"),
                label="PTR",
            )
        )
    return filings


def parse_index_zip(zip_bytes: bytes, last: str, first: str = "") -> list[Filing]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        name = next(n for n in zf.namelist() if n.lower().endswith(".xml"))
        return parse_index_xml(zf.read(name), last, first)


def fetch_index_filings(session, last: str, first: str, year: int) -> list[Filing]:
    resp = session.get(INDEX_ZIP_URL.format(year=year), timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return parse_index_zip(resp.content, last, first)


def find_filings(session, last: str, first: str, years: Iterable[int]) -> list[Filing]:
    """Merge both sources; the search form wins on speed, the ZIP adds dates."""
    by_id: dict[str, Filing] = {}
    for year in years:
        ok = False
        for source in (fetch_search_filings, fetch_index_filings):
            try:
                found = source(session, last, first, year)
            except Exception as exc:  # one source failing must not stop the other
                log.warning("%s failed for %s: %s", source.__name__, year, exc)
                continue
            ok = True
            for f in found:
                known = by_id.get(f.doc_id)
                if known is None:
                    by_id[f.doc_id] = f
                else:
                    known.filing_date = known.filing_date or f.filing_date
                    known.first = known.first or f.first
                    known.state_district = known.state_district or f.state_district
        if not ok:
            # An empty answer here would make the next good poll look like a
            # flood of "new" filings, so fail the whole poll instead.
            raise RuntimeError(f"House Clerk unreachable for {year}; nothing checked")
    return sorted(by_id.values(), key=lambda f: (f.year, f.doc_id))


# --------------------------------------------------------------------------
# PTR PDF parsing
# --------------------------------------------------------------------------

def pdf_to_text(pdf_bytes: bytes) -> str:
    try:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except ImportError:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join(page.extract_text() or "" for page in reader.pages)


_DATE = r"\d{1,2}/\d{1,2}/\d{4}"
_TX_LINE = re.compile(
    rf"^(?P<prefix>(?:.*?\s)?)(?P<type>S \(partial\)|P|S|E)\s+"
    rf"(?P<date>{_DATE})\s+(?P<notified>{_DATE})\s*(?P<rest>.*)$"
)
_OWNER = re.compile(r"^(SP|JT|DC)\s+")
_TICKER = re.compile(r"\(([A-Z][A-Z0-9.\-/]{0,9})\)")
_ASSET_TYPE = re.compile(r"\[([A-Z]{2})\]")
_DOLLARS = re.compile(r"\$[\d,]+")
# Labels print in small caps, so text extraction can give "F S :" for
# "FILING STATUS:", "D :" for "DESCRIPTION:" and so on. Accept both.
_FIELD = re.compile(
    r"^(FILING STATUS|F\s?S|SUBHOLDING OF|S\s?O|DESCRIPTION|D|COMMENTS|C|"
    r"LOCATION|L)\s*:\s*(.*)$"
)
_FIELD_NAMES = {
    "FILING STATUS": "filing_status", "FS": "filing_status",
    "SUBHOLDING OF": "subholding_of", "SO": "subholding_of",
    "DESCRIPTION": "description", "D": "description",
    "COMMENTS": "comments", "C": "comments",
    "LOCATION": None, "L": None,
}
# Lines that end the transactions table or are page furniture.
_STOP = re.compile(
    r"^(\* For the complete list|ASSET CLASS DETAILS|INITIAL PUBLIC OFFERINGS|"
    r"I P O\b|CERTIFICATION AND SIGNATURE|C S\b|Did you purchase any shares)",
    re.I,
)
_NOISE = re.compile(
    r"^(Filing ID #|ID Owner Asset|Type Date|Gains >|\$200\?|"
    r"P(ERIODIC)? T(RANSACTION)? R(EPORT)?$|Clerk of the House|"
    r"TRANSACTIONS$|T$|F I$|FILER INFORMATION)",
    re.I,
)
_OPTION = re.compile(
    r"(?P<verb>[A-Za-z]+)\s+(?P<contracts>[\d,]+)\s+(?P<kind>call|put)\s+options?"
    r"(?:.*?strike price of \$(?P<strike>[\d,.]+))?"
    r"(?:.*?expiration date of (?P<expiry>{date}))?".format(date=_DATE),
    re.I,
)
_SIGNED = re.compile(rf"Digitally Signed:.*?,\s*({_DATE})", re.I)
_FILER = re.compile(r"Name:\s*(.+)")


def _clean(text: str) -> str:
    text = text.replace("\x00", "").replace(" ", " ")
    return re.sub(r"[ \t]+", " ", text)


def _finish(trade: Trade, extra: list[str]) -> Trade:
    """Fold wrapped lines back into the asset name and amount."""
    asset = " ".join([trade.asset, *extra])
    dollars_needed = trade.amount.rstrip().endswith("-")
    if dollars_needed:
        found = _DOLLARS.findall(asset)
        if found:
            trade.amount = f"{trade.amount.rstrip()} {found[-1]}"
            asset = asset.replace(found[-1], " ")
    if m := _TICKER.search(asset):
        trade.ticker = m.group(1)
    if m := _ASSET_TYPE.search(asset):
        trade.asset_type = m.group(1)
    trade.asset = " ".join(_ASSET_TYPE.sub(" ", asset).split())
    trade.amount = " ".join(trade.amount.split())
    if m := _OPTION.search(trade.description):
        trade.option = {
            "action": m.group("verb").lower(),
            "contracts": int(m.group("contracts").replace(",", "")),
            "kind": m.group("kind").lower(),
            "strike": m.group("strike") or "",
            "expiry": m.group("expiry") or "",
        }
    return trade


def parse_ptr_text(text: str) -> dict:
    """Parse the text of an electronically filed PTR.

    Returns {"filer": str, "signed_date": str, "trades": [Trade, ...]}.
    Scanned (paper) PTRs have no text layer and yield no trades.
    """
    text = _clean(text)
    filer = (m.group(1).strip() if (m := _FILER.search(text)) else "")
    signed = (m.group(1) if (m := _SIGNED.search(text)) else "")

    trades: list[Trade] = []
    current: Trade | None = None
    extra: list[str] = []     # wrapped asset/amount text for the current trade
    field_name: str | None = None  # field whose text may wrap onto next lines

    def close():
        nonlocal current, extra, field_name
        if current is not None:
            trades.append(_finish(current, extra))
        current, extra, field_name = None, [], None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _STOP.match(line):
            close()
            continue
        if _NOISE.match(line):
            continue
        if m := _TX_LINE.match(line):
            close()
            prefix = m.group("prefix").strip()
            owner = ""
            if om := _OWNER.match(prefix):
                owner, prefix = om.group(1), prefix[om.end():]
            current = Trade(
                owner=owner,
                asset=prefix,
                tx_type=m.group("type"),
                tx_date=m.group("date"),
                notified_date=m.group("notified"),
                amount=m.group("rest").strip(),
            )
            continue
        if current is None:
            continue
        if fm := _FIELD.match(line):
            key = re.sub(r"\s", "", fm.group(1)) if len(fm.group(1)) <= 3 else fm.group(1)
            field_name = _FIELD_NAMES.get(key)
            if field_name:
                setattr(current, field_name, fm.group(2).strip())
            continue
        if field_name:
            # wrapped text of a DESCRIPTION / COMMENTS / ... field
            setattr(current, field_name, f"{getattr(current, field_name)} {line}".strip())
        else:
            extra.append(line)
    close()
    return {"filer": filer, "signed_date": signed, "trades": trades}


def fetch_ptr(session, filing: Filing) -> dict:
    resp = session.get(filing.pdf_url, timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return parse_ptr_text(pdf_to_text(resp.content))


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------

def _days_between(start: str, end: str) -> int | None:
    try:
        a = dt.datetime.strptime(start, "%m/%d/%Y").date()
        b = dt.datetime.strptime(end, "%m/%d/%Y").date()
    except ValueError:
        return None
    return (b - a).days


def format_alert(filing: Filing, report: dict) -> tuple[str, str]:
    who = report.get("filer") or f"{filing.first} {filing.last}".strip()
    filed = filing.filing_date or report.get("signed_date") or "date unknown"
    trades: list[Trade] = report.get("trades", [])
    tickers = sorted({t.ticker for t in trades if t.ticker})
    subject = f"New PTR: {who} — {', '.join(tickers) or 'see filing'}"

    lines = [
        f"{who} filed a Periodic Transaction Report ({filing.label or 'PTR'}).",
        f"Filed: {filed}   DocID: {filing.doc_id}",
        filing.pdf_url,
        "",
    ]
    if not trades:
        lines.append("No trades could be read from the PDF (it may be a scan). Open the link.")
    for t in trades:
        lag = _days_between(t.tx_date, filed) if filed[:1].isdigit() else None
        lag_txt = f", {lag} days before filing" if lag is not None else ""
        kind = f" [{t.asset_type}]" if t.asset_type else ""
        lines.append(
            f"{t.action:<14} {t.ticker or '?':<6}{kind} {t.amount}  "
            f"traded {t.tx_date}{lag_txt} ({t.owner_name})"
        )
        lines.append(f"    {t.asset}")
        if t.description:
            lines.append(f"    {t.description}")
    lines += ["", "Trades are disclosed up to 45 days late; prices may have moved."]
    return subject, "\n".join(lines)


def send_ntfy(session, subject: str, body: str) -> None:
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    headers = {"Title": subject.encode("utf-8"), "Tags": "chart_with_upwards_trend"}
    if token := os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    session.post(f"{server}/{topic}", data=body.encode("utf-8"), headers=headers,
                 timeout=HTTP_TIMEOUT).raise_for_status()


def send_webhook(session, subject: str, body: str) -> None:
    url = os.environ.get("WEBHOOK_URL")
    if not url:
        return
    text = f"**{subject}**\n{body}"[:1990]  # Discord caps messages at 2000 chars
    # "content" is what Discord reads, "text" is what Slack reads.
    session.post(url, json={"content": text, "text": text},
                 timeout=HTTP_TIMEOUT).raise_for_status()


def send_email(subject: str, body: str) -> None:
    host, to = os.environ.get("SMTP_HOST"), os.environ.get("ALERT_EMAIL_TO")
    if not (host and to):
        return
    port = int(os.environ.get("SMTP_PORT") or "587")
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("ALERT_EMAIL_FROM") or user or to
    msg["To"] = to
    msg.set_content(body)
    smtp_cls = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with smtp_cls(host, port, timeout=HTTP_TIMEOUT) as smtp:
        if port != 465:
            smtp.starttls()
        if user and password:
            smtp.login(user, password)
        smtp.send_message(msg)


def send_alerts(session, subject: str, body: str) -> None:
    print(f"\n=== {subject} ===\n{body}\n", flush=True)
    for name, send in (
        ("ntfy", lambda: send_ntfy(session, subject, body)),
        ("webhook", lambda: send_webhook(session, subject, body)),
        ("email", lambda: send_email(subject, body)),
    ):
        try:
            send()
        except Exception as exc:
            log.error("%s alert failed: %s", name, exc)


# --------------------------------------------------------------------------
# State and trade log
# --------------------------------------------------------------------------

def load_state(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text())


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(path)


CSV_FIELDS = [
    "logged_at", "doc_id", "filer", "filing_date", "owner", "ticker", "asset",
    "asset_type", "action", "tx_date", "notified_date", "amount",
    "option_kind", "option_contracts", "option_strike", "option_expiry",
    "description", "pdf_url",
]


def log_trades(path: Path, filing: Filing, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    with path.open("a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if new_file:
            writer.writeheader()
        now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        for t in report["trades"]:
            writer.writerow({
                "logged_at": now,
                "doc_id": filing.doc_id,
                "filer": report.get("filer", ""),
                "filing_date": filing.filing_date or report.get("signed_date", ""),
                "owner": t.owner_name,
                "ticker": t.ticker,
                "asset": t.asset,
                "asset_type": t.asset_type,
                "action": t.action,
                "tx_date": t.tx_date,
                "notified_date": t.notified_date,
                "amount": t.amount,
                "option_kind": t.option.get("kind", ""),
                "option_contracts": t.option.get("contracts", ""),
                "option_strike": t.option.get("strike", ""),
                "option_expiry": t.option.get("expiry", ""),
                "description": t.description,
                "pdf_url": filing.pdf_url,
            })


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def years_to_check(today: dt.date) -> list[int]:
    # In January, reports for late-December trades may land in either year.
    return [today.year - 1, today.year] if today.month == 1 else [today.year]


def check_once(session, args) -> int:
    """Run one poll. Returns the number of new filings handled."""
    state_path = Path(args.state_file)
    state = load_state(state_path)
    first_run = state is None
    state = state or {"seen": {}}
    years = args.year or years_to_check(dt.date.today())

    filings = find_filings(session, args.last, args.first, years)
    new = [f for f in filings if f.doc_id not in state["seen"]]
    log.info("%d PTRs found for %s, %d new", len(filings), args.last, len(new))

    if first_run and not args.alert_existing:
        # Don't flood alerts with every past filing on the first run.
        for f in new:
            state["seen"][f.doc_id] = {"year": f.year, "seeded": True}
        if not args.dry_run:
            save_state(state_path, state)
        log.info("First run: recorded %d existing PTRs without alerting. "
                 "Use --alert-existing to alert on them.", len(new))
        return 0

    for f in new:
        try:
            report = fetch_ptr(session, f)
        except Exception as exc:
            log.error("Could not read PTR %s: %s", f.doc_id, exc)
            report = {"filer": "", "signed_date": "", "trades": []}
        subject, body = format_alert(f, report)
        if args.dry_run:
            print(f"\n[dry run] {subject}\n{body}\n")
            continue
        send_alerts(session, subject, body)
        if report["trades"]:
            log_trades(Path(args.log_file), f, report)
        state["seen"][f.doc_id] = {
            "year": f.year,
            "filing_date": f.filing_date or report.get("signed_date", ""),
            "trades": len(report["trades"]),
            "alerted_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }
        save_state(state_path, state)
    return len(new)


def build_arg_parser() -> argparse.ArgumentParser:
    here = Path(__file__).resolve().parent
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--last", default=os.environ.get("MEMBER_LAST") or "Pelosi",
                   help="Member's last name (default: Pelosi)")
    p.add_argument("--first", default=os.environ.get("MEMBER_FIRST") or "Nancy",
                   help="Member's first name, to tell apart members who share a last name")
    p.add_argument("--year", type=int, action="append",
                   help="Filing year to check (repeatable; default: current year)")
    p.add_argument("--state-file", default=str(here / "state.json"))
    p.add_argument("--log-file", default=str(here / "trades.csv"))
    p.add_argument("--loop", type=int, metavar="SECONDS",
                   help="Keep running, polling every SECONDS (min 60)")
    p.add_argument("--alert-existing", action="store_true",
                   help="On the first run, alert on filings already posted")
    p.add_argument("--dry-run", action="store_true",
                   help="Print alerts instead of sending them; don't update state")
    p.add_argument("--parse-pdf", metavar="FILE",
                   help="Parse a local PTR PDF, print its trades and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.parse_pdf:
        report = parse_ptr_text(pdf_to_text(Path(args.parse_pdf).read_bytes()))
        report["trades"] = [asdict(t) for t in report["trades"]]
        print(json.dumps(report, indent=2))
        return 0

    session = make_session()
    if not args.loop:
        try:
            check_once(session, args)
        except Exception as exc:
            log.error("%s", exc)
            return 1
        return 0

    interval = max(60, args.loop)
    log.info("Polling every %d s. Ctrl-C to stop.", interval)
    while True:
        try:
            check_once(session, args)
        except Exception:
            log.exception("Poll failed; will retry")
        time.sleep(interval)


if __name__ == "__main__":
    sys.exit(main())

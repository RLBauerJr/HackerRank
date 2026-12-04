"""Offline tests: fixtures follow the House Clerk's published formats."""

import csv
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

import pelosi_alerts as pa

PTR_TEXT = """\
Filing ID #20026590
P T R
Clerk of the House of Representatives • Legislative Resource Center • B81 Cannon Building • Washington, DC 20515
F I
Name: Hon. Nancy Pelosi
Status: Member
State/District: CA11
T
ID Owner Asset Transaction Date Notification Amount Cap.
Type Date Gains >
$200?
SP Alphabet Inc. - Class A Common Stock P 01/14/2025 01/14/2025 $250,001 -
(GOOGL) [OP] $500,000
F S : New
D : Purchased 50 call options with a strike price of $150 and an expiration
date of 1/16/2026.
SP NVIDIA Corporation - Common Stock (NVDA) [ST] S (partial) 12/20/2024 12/20/2024 $1,000,001 - $5,000,000
F S : New
D : Sold 10,000 shares.
Filing ID #20026590
ID Owner Asset Transaction Date Notification Amount Cap.
Type Date Gains >
$200?
SP Palo Alto Networks, Inc. - Common S 12/20/2024 12/20/2024 $1,000,001 -
Stock (PANW) [ST] $5,000,000
FILING STATUS: New
DESCRIPTION: Exercised 140 call options with a strike price of $100 and an expiration date of 12/20/2024.
JT Tempus AI, Inc. Class A Common Stock P 01/14/2025 01/14/2025 $50,001 - $100,000
(TEM) [OP]
F S : New
D : Purchased 50 call options with a strike price of $20 and an expiration date of 1/16/2026.
* For the complete list of asset type abbreviations, please visit https://fd.house.gov/reference/asset-type-codes.aspx.
I P O
Did you purchase any shares allocated as a part of an Initial Public Offering?
Yes No
C S
I CERTIFY that the statements I have made on the attached Report are true.
Digitally Signed: Hon. Nancy Pelosi , 01/17/2025
"""


def test_parse_ptr_text():
    report = pa.parse_ptr_text(PTR_TEXT)
    assert report["filer"] == "Hon. Nancy Pelosi"
    assert report["signed_date"] == "01/17/2025"
    trades = report["trades"]
    assert [t.ticker for t in trades] == ["GOOGL", "NVDA", "PANW", "TEM"]
    assert [t.action for t in trades] == ["BUY", "SELL (partial)", "SELL", "BUY"]
    assert [t.asset_type for t in trades] == ["OP", "ST", "ST", "OP"]
    assert [t.owner_name for t in trades] == ["Spouse", "Spouse", "Spouse", "Joint"]
    assert [t.amount for t in trades] == [
        "$250,001 - $500,000",
        "$1,000,001 - $5,000,000",
        "$1,000,001 - $5,000,000",
        "$50,001 - $100,000",
    ]

    googl = trades[0]
    assert googl.asset == "Alphabet Inc. - Class A Common Stock (GOOGL)"
    assert googl.tx_date == "01/14/2025"
    assert googl.filing_status == "New"
    assert googl.description.endswith("expiration date of 1/16/2026.")
    assert googl.option == {
        "action": "purchased", "contracts": 50, "kind": "call",
        "strike": "150", "expiry": "1/16/2026",
    }
    assert trades[1].description == "Sold 10,000 shares."
    assert trades[1].option == {}
    assert trades[2].asset == "Palo Alto Networks, Inc. - Common Stock (PANW)"
    assert trades[2].option["action"] == "exercised"
    assert trades[2].option["contracts"] == 140
    # The text after the last trade must not leak into its description.
    assert "Initial Public Offering" not in trades[3].description


def test_scanned_pdf_text_yields_no_trades():
    assert pa.parse_ptr_text("")["trades"] == []


def test_pdf_round_trip():
    reportlab = pytest.importorskip("reportlab")  # noqa: F841
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in PTR_TEXT.splitlines():
        if y < 50:
            c.showPage()
            y = 750
        c.setFont("Helvetica", 8)
        c.drawString(30, y, line.replace("•", "-"))
        y -= 12
    c.save()

    report = pa.parse_ptr_text(pa.pdf_to_text(buf.getvalue()))
    assert [t.ticker for t in report["trades"]] == ["GOOGL", "NVDA", "PANW", "TEM"]


INDEX_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<FinancialDisclosure>
  <Member><Prefix>Hon.</Prefix><Last>Pelosi</Last><First>Nancy</First><Suffix/>
    <FilingType>P</FilingType><StateDst>CA11</StateDst><Year>2025</Year>
    <FilingDate>1/17/2025</FilingDate><DocID>20026590</DocID></Member>
  <Member><Prefix>Hon.</Prefix><Last>Pelosi</Last><First>Nancy</First><Suffix/>
    <FilingType>O</FilingType><StateDst>CA11</StateDst><Year>2025</Year>
    <FilingDate>5/15/2025</FilingDate><DocID>10063228</DocID></Member>
  <Member><Prefix>Hon.</Prefix><Last>Smith</Last><First>Adam</First><Suffix/>
    <FilingType>P</FilingType><StateDst>WA09</StateDst><Year>2025</Year>
    <FilingDate>2/1/2025</FilingDate><DocID>20026999</DocID></Member>
</FinancialDisclosure>
"""


def make_zip(xml: bytes = INDEX_XML) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("2025FD.txt", "ignored")
        zf.writestr("2025FD.xml", xml)
    return buf.getvalue()


def test_parse_index_zip_keeps_only_member_ptrs():
    filings = pa.parse_index_zip(make_zip(), "Pelosi", "Nancy")
    assert [(f.doc_id, f.filing_date) for f in filings] == [("20026590", "1/17/2025")]
    assert filings[0].pdf_url.endswith("/public_disc/ptr-pdfs/2025/20026590.pdf")


SEARCH_HTML = """
<table class="library-table">
<thead><tr><th>Name</th><th>Office</th><th>Filing Year</th><th>Filing</th></tr></thead>
<tbody>
<tr><td class="memberName"><a href="public_disc/ptr-pdfs/2025/20026590.pdf" target="_blank">Pelosi, Hon.. Nancy</a></td>
    <td>CA11</td><td>2025</td><td>PTR Original</td></tr>
<tr><td class="memberName"><a href="public_disc/ptr-pdfs/2025/20027001.pdf">Pelosi, Hon.. Nancy</a></td>
    <td>CA11</td><td>2025</td><td>PTR Original</td></tr>
<tr><td class="memberName"><a href="public_disc/financial-pdfs/2025/10063228.pdf">Pelosi, Hon.. Nancy</a></td>
    <td>CA11</td><td>2025</td><td>FD Original</td></tr>
</tbody></table>
"""


def test_parse_search_results_skips_annual_reports():
    filings = pa.parse_search_results(SEARCH_HTML, "Pelosi", "Nancy")
    assert [f.doc_id for f in filings] == ["20026590", "20027001"]
    assert filings[0].label == "PTR Original"
    assert filings[0].state_district == "CA11"


class FakeResponse:
    def __init__(self, status=200, text="", content=b""):
        self.status_code, self.text, self.content = status, text, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """Serves the search page, index ZIP and PTR text; records alert posts."""

    def __init__(self, search_html, zip_bytes):
        self.search_html, self.zip_bytes = search_html, zip_bytes
        self.posts = []

    def post(self, url, data=None, json=None, headers=None, timeout=None):
        if url == pa.SEARCH_URL:
            return FakeResponse(text=self.search_html)
        self.posts.append((url, data, json))
        return FakeResponse()

    def get(self, url, timeout=None):
        if url.endswith("FD.zip"):
            return FakeResponse(content=self.zip_bytes)
        if url.endswith(".pdf"):
            return FakeResponse(content=b"%PDF")
        return FakeResponse(status=404)


def run_args(tmp_path, **kw):
    base = dict(last="Pelosi", first="Nancy", year=[2025],
                state_file=str(tmp_path / "state.json"),
                log_file=str(tmp_path / "trades.csv"),
                alert_existing=False, dry_run=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_check_once_seeds_then_alerts_on_new_filing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pa, "pdf_to_text", lambda _: PTR_TEXT)
    monkeypatch.setenv("NTFY_TOPIC", "my-secret-topic")
    for var in ("WEBHOOK_URL", "SMTP_HOST"):
        monkeypatch.delenv(var, raising=False)

    # First run: only the first filing exists; it is recorded, not alerted.
    first_page = SEARCH_HTML.replace("20027001", "20026590")
    session = FakeSession(first_page, make_zip())
    assert pa.check_once(session, run_args(tmp_path)) == 0
    assert session.posts == []
    assert set(json.loads((tmp_path / "state.json").read_text())["seen"]) == {"20026590"}

    # Second run: a new filing appears and triggers one alert.
    session = FakeSession(SEARCH_HTML, make_zip())
    assert pa.check_once(session, run_args(tmp_path)) == 1
    assert len(session.posts) == 1
    url, body, _ = session.posts[0]
    assert url == "https://ntfy.sh/my-secret-topic"
    assert b"GOOGL" in body and b"20027001" in body
    assert "New PTR: Hon. Nancy Pelosi" in capsys.readouterr().out

    rows = list(csv.DictReader((tmp_path / "trades.csv").open()))
    assert [r["ticker"] for r in rows] == ["GOOGL", "NVDA", "PANW", "TEM"]
    assert rows[0]["option_kind"] == "call" and rows[0]["option_strike"] == "150"

    # Third run: nothing new, nothing sent.
    session = FakeSession(SEARCH_HTML, make_zip())
    assert pa.check_once(session, run_args(tmp_path)) == 0
    assert session.posts == []


def test_search_failure_falls_back_to_index(tmp_path, monkeypatch):
    monkeypatch.setattr(pa, "pdf_to_text", lambda _: PTR_TEXT)

    class BrokenSearch(FakeSession):
        def post(self, url, **kw):
            if url == pa.SEARCH_URL:
                return FakeResponse(status=500)
            return super().post(url, **kw)

    filings = pa.find_filings(BrokenSearch("", make_zip()), "Pelosi", "Nancy", [2025])
    assert [f.doc_id for f in filings] == ["20026590"]
    assert filings[0].filing_date == "1/17/2025"


def test_format_alert_reports_disclosure_lag():
    filing = pa.Filing(doc_id="20026590", year=2025, last="Pelosi", first="Nancy",
                       filing_date="1/17/2025")
    subject, body = pa.format_alert(filing, pa.parse_ptr_text(PTR_TEXT))
    assert subject == "New PTR: Hon. Nancy Pelosi — GOOGL, NVDA, PANW, TEM"
    assert "traded 12/20/2024, 28 days before filing" in body
    assert "traded 01/14/2025, 3 days before filing" in body


def test_unreachable_clerk_does_not_seed_empty_state(tmp_path):
    class Down(FakeSession):
        def post(self, url, **kw):
            return FakeResponse(status=503)

        def get(self, url, **kw):
            return FakeResponse(status=503)

    with pytest.raises(RuntimeError):
        pa.check_once(Down("", b""), run_args(tmp_path))
    assert not (tmp_path / "state.json").exists()


def test_dry_run_first_run_writes_no_state(tmp_path):
    session = FakeSession(SEARCH_HTML, make_zip())
    pa.check_once(session, run_args(tmp_path, dry_run=True))
    assert not (tmp_path / "state.json").exists()


def test_empty_env_vars_from_unset_secrets_use_defaults(tmp_path, monkeypatch):
    # GitHub Actions passes unset secrets as empty strings.
    monkeypatch.setattr(pa, "pdf_to_text", lambda _: PTR_TEXT)
    for var in ("NTFY_SERVER", "NTFY_TOKEN", "WEBHOOK_URL", "SMTP_HOST", "SMTP_PORT"):
        monkeypatch.setenv(var, "")
    monkeypatch.setenv("NTFY_TOPIC", "t")
    data = tmp_path / "data"  # does not exist yet
    args = run_args(tmp_path, state_file=str(data / "state.json"),
                    log_file=str(data / "trades.csv"), alert_existing=True)
    session = FakeSession(SEARCH_HTML, make_zip())
    assert pa.check_once(session, args) == 2
    assert [url for url, _, _ in session.posts] == ["https://ntfy.sh/t"] * 2
    assert (data / "state.json").exists() and (data / "trades.csv").exists()

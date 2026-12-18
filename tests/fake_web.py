"""Stubbed downloads for the ISIN backfill (tickbase#17): the official listing
files (Euronext stocks and ETFs, Xetra's page and its CSV) and OpenFIGI's
mapping api, behind an `httpx.MockTransport`. Excerpts of the real files,
with their preambles, quoting and byte-order mark."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx

# An excerpt of Euronext's stocks download (dm_all_stock).
EURONEXT_STOCKS = (
    "﻿Name;ISIN;Symbol;Market;Currency;\"Open Price\";\"High Price\";\"low Price\";\"last Price\";"
    "\"last Trade MIC Time\";\"Time Zone\";Volume;Turnover;\"Closing Price\";\"Closing Price DateTime\"\n"
    "\"European Equities\"\n"
    "\"18 Dec 2026\"\n"
    "\"All datapoints provided as of end of last active trading day.\"\n"
    "2CRSI;FR0013341781;AL2SI;\"Euronext Growth Paris\";EUR;19.35;19.63;18.62;19.60;\"17/12/2026 17:35\";CET;208048;3986594.68;19.60;17/12/2026\n"
    "\"3D SYSTEMS CORP\";US88554D2053;1DDD;\"Euronext Global Equity Market\";EUR;1.186;1.186;1.186;1.186;\"17/12/2026 16:55\";CET;200;237.20;1.205;17/12/2026\n"
    "\"AB INBEV\";BE0974293251;ABI;\"Euronext Brussels\";EUR;69.68;69.90;68.90;69.52;\"17/12/2026 17:37\";CET;1902296;132077713.75;69.52;17/12/2026\n"
    "\"ASML HOLDING\";NL0010273215;ASML;\"Euronext Amsterdam\";EUR;1269.60;1308.80;1263.40;1299.00;\"17/12/2026 18:20\";CET;812824;1051543379.60;1299.00;17/12/2026\n"
    "EDP;PTEDP0AM0009;EDP;\"Euronext Lisbon\";EUR;4.925;4.971;4.922;4.945;\"17/12/2026 22:35\";BST;5612155;27763122.63;4.945;17/12/2026\n"
    "ENI;IT0003132476;ENI;\"Euronext Milan\";EUR;22.75;23.20;22.635;23.20;\"17/12/2026 17:35\";CET;8643034;199497116.57;23.20;17/12/2026\n"
    "EQUINOR;NO0010096985;EQNR;\"Oslo Børs\";NOK;363.60;368.10;363.10;368.00;\"17/12/2026 16:29\";CET;2153302;790075427.10;368.00;17/12/2026\n"
    "LVMH;FR0000121014;MC;\"Euronext Paris\";EUR;359.45;363.15;357.80;362.95;\"17/12/2026 18:21\";CET;697637;252254293.70;362.95;17/12/2026\n"
    "\"RYANAIR HOLD. PLC\";IE00BYTBXV33;RYA;\"Euronext Dublin\";EUR;26.03;26.08;25.73;25.95;\"17/12/2026 21:01\";IST;2099948;54459018.48;25.95;17/12/2026\n"
    "SANOFI;FR0000120578;SAN;\"Euronext Paris\";EUR;96.83;97.00;95.84;96.44;\"17/12/2026 17:35\";CET;1991299;192017494.52;96.44;17/12/2026\n"
    "SOLVAY;BE0003470755;SOLB;\"Euronext Brussels, Paris\";EUR;30.00;30.10;29.90;30.05;\"17/12/2026 17:35\";CET;1000;30050.00;30.05;17/12/2026\n"
    # A wrong check digit (Sanofi's ISIN, last digit changed).
    "BADCO;FR0000120579;BAD;\"Euronext Paris\";EUR;1;1;1;1;\"17/12/2026 17:35\";CET;1;1;1;17/12/2026\n"
    # One Symbol on one venue with two ISINs.
    "\"TWIN A\";FR0000121014;TWIN;\"Euronext Paris\";EUR;1;1;1;1;\"17/12/2026 17:35\";CET;1;1;1;17/12/2026\n"
    "\"TWIN B\";FR0000120578;TWIN;\"Euronext Paris\";EUR;1;1;1;1;\"17/12/2026 17:35\";CET;1;1;1;17/12/2026\n"
)

# An excerpt of Euronext's ETF download (etf-all-markets): other columns.
EURONEXT_ETFS = (
    "﻿\"Instrument Fullname\";\"ESG Classification\";Name;ISIN;Symbol;Market;Currency;\"Open Price\";"
    "\"High Price\";\"low Price\";\"last Price\";\"last Trade MIC Time\";\"Time Zone\";Volume;Turnover;"
    "\"Closing Price\";\"Closing Price DateTime\"\n"
    "\"European Trackers\"\n"
    "\"18 Dec 2026\"\n"
    "\"All datapoints provided as of end of last active trading day.\"\n"
    "\"iShares Core MSCI World UCITS ETF USD (Acc)\";\"ESG ETF art. 8\";\"ISHARES CORE MSCI W\";IE00B4L5Y983;IWDA;\"Euronext Amsterdam\";EUR;100;101;99;100.5;\"17/12/2026 17:35\";CET;1;1;100.5;17/12/2026\n"
    "\"Vanguard FTSE All-World UCITS ETF (Acc)\";-;\"VANGUARD FTSE AW\";IE00BK5BQT80;VWCE;\"ETF Plus\";EUR;140;141;139;140.5;\"17/12/2026 17:35\";CET;1;1;140.5;17/12/2026\n"
    "\"Amundi MSCI World UCITS ETF\";-;\"AMUNDI MSCI WORLD\";LU1681043599;CW8;\"Euronext Paris\";EUR;600;601;599;600.5;\"17/12/2026 17:35\";CET;1;1;600.5;17/12/2026\n"
    "\"iShares $ Asia IG Corp Bond\";\"ESG ETF art. 8\";\"$Asia IG Corp US A\";IE0007G78AC4;ASIG;\"Euronext Amsterdam - Multi-currency Trading\";USD;5.409;5.409;5.406;5.406;\"17/12/2026 17:35\";CET;13516;73081.16;5.406;17/12/2026\n"
)

XETRA_CSV_PATH = "/resource/blob/1528/0123abcd/data/t7-xetr-allTradableInstruments.csv"

XETRA_PAGE = (
    "<html><body><h1>Instruments</h1>"
    "<a href=\"/resource/blob/9/x/data/other.csv\">Something else</a>"
    f"<a href=\"{XETRA_CSV_PATH}\" class=\"download\">All tradable instruments</a>"
    "</body></html>"
)

# An excerpt of Xetra's "All tradable instruments" (the real one has 153 columns).
XETRA_CSV = (
    "Market:;XETR\n"
    "Date Last Update:;18.12.2026\n"
    "Product Status;Instrument Status;Instrument;ISIN;Product ID;Instrument ID;WKN;Mnemonic;MIC Code;Instrument Type\n"
    "Active;Active;SAP SE O.N.;DE0007164600;1;2;716460;SAP;XETR;CS\n"
    "Active;Active;ISHSIII-CORE MSCI WLD DLA;IE00B4L5Y983;3;4;A0RPWH;EUNL;XETR;ETF\n"
    "Active;PendingDeletion;NO MNEMONIC AG;DE000A0D6554;5;6;A0D655;;XETR;CS\n"
)


@dataclass
class FakeWeb:
    """The stubbed internet. `files` maps a source to its body (None: that
    download fails). `figi` maps (ISIN, exchange code) to the tickers OpenFIGI
    returns; a job not in it gets OpenFIGI's "No identifier found." warning,
    one in `figi_job_errors` an error. `figi_statuses` are answered (in order)
    before the real answers, e.g. [429] for one rate-limited request."""

    files: dict[str, str | None] = field(default_factory=lambda: {
        "euronext_stocks": EURONEXT_STOCKS,
        "euronext_etfs": EURONEXT_ETFS,
        "xetra_page": XETRA_PAGE,
        "xetra_csv": XETRA_CSV,
    })
    figi: dict[tuple[str, str], list[str]] = field(default_factory=lambda: {
        ("FR0000120578", "FP"): ["SAN"],
        ("FR0000121014", "FP"): ["MC"],
        ("NL0010273215", "NA"): ["ASML"],
        ("BE0974293251", "BB"): ["ABI"],
        ("BE0003470755", "BB"): ["SOLB"],
        ("BE0003470755", "FP"): ["SOLB"],
        ("PTEDP0AM0009", "PL"): ["EDP"],
        ("IT0003132476", "IM"): ["ENI"],
        ("NO0010096985", "NO"): ["EQNR"],
        ("IE00BYTBXV33", "ID"): ["RYA"],
        ("FR0013341781", "FP"): ["AL2SI"],
        ("IE00B4L5Y983", "NA"): ["IWDA"],
        ("IE00BK5BQT80", "IM"): ["VWCE"],
        ("LU1681043599", "FP"): ["CW8"],
        ("DE0007164600", "GR"): ["SAP"],
        ("IE00B4L5Y983", "GR"): ["EUNL"],
    })
    figi_job_errors: set[tuple[str, str]] = field(default_factory=set)
    figi_statuses: list[int] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    @property
    def figi_requests(self) -> list[list[dict]]:
        return [json.loads(r.content) for r in self.requests if r.url.host == "api.openfigi.com"]

    def _file(self, name: str) -> httpx.Response:
        body = self.files.get(name)
        if body is None:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, content=body.encode("utf-8"), headers={"content-type": "text/csv;charset=UTF-8"})

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if host == "live.euronext.com":
            assert request.method == "POST"
            assert b"args%5Bfe_type%5D=csv" in request.content
            if "/stocks/" in path:
                return self._file("euronext_stocks")
            if "/etf-all-markets/" in path:
                return self._file("euronext_etfs")
        if host == "www.xetra.com":
            if path == XETRA_CSV_PATH:
                return self._file("xetra_csv")
            if path.endswith("/instruments/instruments"):
                return self._file("xetra_page")
        if host == "api.openfigi.com" and path == "/v3/mapping":
            if self.figi_statuses:
                status = self.figi_statuses.pop(0)
                return httpx.Response(status, text="no", headers={"ratelimit-reset": "7"})
            answers = []
            for job in json.loads(request.content):
                key = (job["idValue"], job["exchCode"])
                if key in self.figi_job_errors:
                    answers.append({"error": "Invalid idValue."})
                elif key in self.figi:
                    answers.append({"data": [
                        {"figi": "BBG000000000", "ticker": t, "exchCode": job["exchCode"]} for t in self.figi[key]
                    ]})
                else:
                    answers.append({"warning": "No identifier found."})
            return httpx.Response(200, json=answers)
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

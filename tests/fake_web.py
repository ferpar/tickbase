"""Stubbed downloads for the ISIN backfill (tickbase#17, #21): the official
listing files (Euronext stocks and ETFs, Xetra's page and its CSV), ESMA
FIRDS (its file index and the weekly equities files) and OpenFIGI's mapping
api, behind an `httpx.MockTransport`. Excerpts of the real files, with their
preambles, quoting, byte-order mark and XML namespaces."""

from __future__ import annotations

import io
import json
import zipfile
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


# --- ESMA FIRDS -----------------------------------------------------------------

FIRDS_DATE = "20261212"

# Real records from FULINS_E_20261212 (verbatim, one per line), split over two
# parts as ESMA does. Banco Santander also trades on Xetra (XETB): not a BME
# venue, so not read.
FIRDS_RECORDS_1 = [
    "<RefData><FinInstrmGnlAttrbts><Id>ES0113900J37</Id><FullNm>Banco Santander S.A. ACCIONES NOM. EO 0,50</FullNm><ShrtNm>SAN/AC 0.50</ShrtNm><ClssfctnTp>ESVUFR</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>5493006QMFDDMYWIAM13</Issr><TradgVnRltdAttrbts><Id>XETB</Id><IssrReq>false</IssrReq><FrstTradDt>1998-10-12T05:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2023-02-07</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    "<RefData><FinInstrmGnlAttrbts><Id>ES0113900J37</Id><FullNm>BANCO SANTANDER S.A.</FullNm><ShrtNm>SAN/AC 0.50</ShrtNm><ClssfctnTp>ESVUFR</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>5493006QMFDDMYWIAM13</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><AdmssnApprvlDtByIssr>1999-06-14T00:00:00Z</AdmssnApprvlDtByIssr><ReqForAdmssnDt>2001-10-31T00:00:00Z</ReqForAdmssnDt><FrstTradDt>1999-06-14T00:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    "<RefData><FinInstrmGnlAttrbts><Id>ES0113211835</Id><FullNm>BANCO BILBAO VIZCAYA ARGENTARIA, S.A.</FullNm><ShrtNm>BBVA/AC 0.49</ShrtNm><ClssfctnTp>ESVUFR</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>K8MS7FD7N5Z2WQ51AZ71</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><AdmssnApprvlDtByIssr>1998-07-13T00:00:00Z</AdmssnApprvlDtByIssr><ReqForAdmssnDt>2007-09-10T00:00:00Z</ReqForAdmssnDt><FrstTradDt>1998-07-13T00:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    "<RefData><FinInstrmGnlAttrbts><Id>ES0148396007</Id><FullNm>INDUSTRIA DE DISE\u00d1O TEXTIL S.A. INDITEX-</FullNm><ShrtNm>ITX/AC 0.03</ShrtNm><ClssfctnTp>ESVUFB</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>549300TTCXZOGZM2EY83</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><AdmssnApprvlDtByIssr>2014-07-28T00:00:00Z</AdmssnApprvlDtByIssr><ReqForAdmssnDt>2001-05-22T00:00:00Z</ReqForAdmssnDt><FrstTradDt>2014-07-28T00:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    "<RefData><FinInstrmGnlAttrbts><Id>NL00150001S5</Id><FullNm>Kingfish Zeeland B.V.</FullNm><ShrtNm>KINGFISH ZEELAN/SH VTG FPD</ShrtNm><ClssfctnTp>ECVUFB</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>9845004WD3997B9F1061</Issr><TradgVnRltdAttrbts><Id>STUB</Id><IssrReq>false</IssrReq><FrstTradDt>2021-06-03T07:30:00Z</FrstTradDt><TermntnDt>9999-12-31T22:00:00Z</TermntnDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>NO</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-11-18</FrDt></PblctnPrd><RlvntTradgVn>MERK</RlvntTradgVn></TechAttrbts></RefData>",
]
FIRDS_RECORDS_2 = [
    "<RefData><FinInstrmGnlAttrbts><Id>ES0144580Y14</Id><FullNm>ACCIONES IBERDROLA</FullNm><ShrtNm>IBE/AC 0.75</ShrtNm><ClssfctnTp>ESVUFB</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>5QK37QC7NWOJ8D7WVQ45</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><AdmssnApprvlDtByIssr>2007-10-08T00:00:00Z</AdmssnApprvlDtByIssr><ReqForAdmssnDt>1995-10-30T00:00:00Z</ReqForAdmssnDt><FrstTradDt>2007-10-08T00:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    "<RefData><FinInstrmGnlAttrbts><Id>ES0178430E18</Id><FullNm>TELEFONICA,S.A.</FullNm><ShrtNm>TEF/AC 1.00</ShrtNm><ClssfctnTp>ESVUFB</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>549300EEJH4FEPDBBR25</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><AdmssnApprvlDtByIssr>1999-07-26T00:00:00Z</AdmssnApprvlDtByIssr><ReqForAdmssnDt>1995-10-30T00:00:00Z</ReqForAdmssnDt><FrstTradDt>1999-07-26T00:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    "<RefData><FinInstrmGnlAttrbts><Id>ES0171996095</Id><FullNm>GRIFOLS S.A. CLASE B</FullNm><ShrtNm>GRF/ACSVT B</ShrtNm><ClssfctnTp>EPNRPB</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>959800HSSNXWRKBK4N60</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><AdmssnApprvlDtByIssr>2016-01-04T00:00:00Z</AdmssnApprvlDtByIssr><ReqForAdmssnDt>2011-06-01T00:00:00Z</ReqForAdmssnDt><FrstTradDt>2016-01-04T00:00:00Z</FrstTradDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
    # Made up: a share whose trading on XMAD ended (TermntnDt before today).
    "<RefData><FinInstrmGnlAttrbts><Id>ES0105066007</Id><FullNm>CELLNEX TELECOM, S.A.</FullNm><ShrtNm>CLNX/AC 0.25</ShrtNm><ClssfctnTp>ESVUFB</ClssfctnTp><NtnlCcy>EUR</NtnlCcy><CmmdtyDerivInd>false</CmmdtyDerivInd></FinInstrmGnlAttrbts><Issr>5493008T4YG3AQUI7P67</Issr><TradgVnRltdAttrbts><Id>XMAD</Id><IssrReq>true</IssrReq><FrstTradDt>2015-05-07T00:00:00Z</FrstTradDt><TermntnDt>2026-01-30T16:30:00Z</TermntnDt></TradgVnRltdAttrbts><TechAttrbts><RlvntCmptntAuthrty>ES</RlvntCmptntAuthrty><PblctnPrd><FrDt>2025-06-12</FrDt></PblctnPrd><RlvntTradgVn>XMAD</RlvntTradgVn></TechAttrbts></RefData>",
]


def firds_xml(name: str, records: list[str]) -> str:
    """A FULINS file around `records`, with the real file's envelope."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<BizData xsi:schemaLocation="urn:iso:std:iso:20022:tech:xsd:head.003.001.01 head.003.001.01.xsd" '
        'xmlns="urn:iso:std:iso:20022:tech:xsd:head.003.001.01" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        '<Hdr><AppHdr xmlns="urn:iso:std:iso:20022:tech:xsd:head.001.001.01"><Fr><OrgId><Id><OrgId><Othr><Id>EU</Id>'
        f'</Othr></OrgId></Id></OrgId></Fr><BizMsgIdr>{name}</BizMsgIdr><MsgDefIdr>auth.017.001.02</MsgDefIdr></AppHdr></Hdr>'
        '<Pyld><Document xmlns="urn:iso:std:iso:20022:tech:xsd:auth.017.001.02">'
        '<FinInstrmRptgRefDataRpt><RptHdr><RptgNtty><NtlCmptntAuthrty>EU</NtlCmptntAuthrty></RptgNtty>'
        '<RptgPrd><Dt>2026-12-12</Dt></RptgPrd></RptHdr>'
        + "".join(records)
        + "</FinInstrmRptgRefDataRpt></Document></Pyld></BizData>"
    )


def firds_zip(name: str, xml: str) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{name}.xml", xml)
    return out.getvalue()


def firds_index(date: str = FIRDS_DATE, parts: int = 2, older: bool = True) -> str:
    """The FIRDS file index's answer (Solr JSON) for the equities files,
    newest first: this week's parts, then last week's."""
    docs = []
    weeks = [(date, f"{date[:4]}-{date[4:6]}-{date[6:]}T00:00:00Z")]
    if older:
        weeks.append(("20261205", "2026-12-05T00:00:00Z"))
    for day, published in weeks:
        for n in range(1, parts + 1):
            name = f"FULINS_E_{day}_{n:02d}of{parts:02d}.zip"
            docs.append({"file_name": name, "file_type": "FULINS", "publication_date": published,
                         "download_link": f"https://firds.esma.europa.eu/firds/{name}"})
    return json.dumps({"responseHeader": {"status": 0}, "response": {"numFound": len(docs), "start": 0, "docs": docs}})


def firds_files() -> dict[str, bytes]:
    out = {}
    for n, records in ((1, FIRDS_RECORDS_1), (2, FIRDS_RECORDS_2)):
        name = f"FULINS_E_{FIRDS_DATE}_{n:02d}of02"
        out[f"{name}.zip"] = firds_zip(name, firds_xml(name, records))
    return out


@dataclass
class FakeWeb:
    """The stubbed internet. `files` maps a source to its body (None: that
    download fails). `figi` maps (ISIN, exchange code) to the tickers OpenFIGI
    returns; a job not in it gets OpenFIGI's "No identifier found." warning,
    one in `figi_job_errors` an error. `figi_statuses` are answered (in order)
    before the real answers, e.g. [429] for one rate-limited request."""

    files: dict[str, str | bytes | None] = field(default_factory=lambda: {
        "euronext_stocks": EURONEXT_STOCKS,
        "euronext_etfs": EURONEXT_ETFS,
        "xetra_page": XETRA_PAGE,
        "xetra_csv": XETRA_CSV,
        "firds_index": firds_index(),
        **firds_files(),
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
        # FIRDS ISINs on BME, as OpenFIGI maps them on SM.
        ("ES0113900J37", "SM"): ["SAN"],
        ("ES0113211835", "SM"): ["BBVA"],
        ("ES0148396007", "SM"): ["ITX"],
        ("ES0144580Y14", "SM"): ["IBE"],
        ("ES0178430E18", "SM"): ["TEF"],
        ("ES0171996095", "SM"): ["GRF/P"],
        ("ES0105066007", "SM"): ["CLNX"],
    })
    figi_job_errors: set[tuple[str, str]] = field(default_factory=set)
    figi_statuses: list[int] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    @property
    def figi_requests(self) -> list[list[dict]]:
        return [json.loads(r.content) for r in self.requests if r.url.host == "api.openfigi.com"]

    @staticmethod
    def _tv_hit(symbol, source_id, country, currency, type_, isin=None):
        # TradingView wraps the matched substring in <em>; highlight the whole
        # ticker, as the live endpoint does for an exact-prefix match.
        return {
            "symbol": f"<em>{symbol}</em>",
            "exchange": source_id,
            "source_id": source_id,
            "prefix": source_id if source_id == "EURONEXT" else None,
            "type": type_,
            "country": country,
            "currency_code": currency,
            "isin": isin,
            "description": f"<em>{symbol}</em> desc",
        }

    # A tiny TradingView symbol-search corpus keyed by the search `text`.
    # Each hit mirrors the shape of the live `symbol_search/v3/` answer.
    tv: dict[str, list[dict]] = field(default_factory=lambda: {
        "SAN": [
            FakeWeb._tv_hit("SAN", "BME", "ES", "EUR", "stock", "ES0113900J37"),
            FakeWeb._tv_hit("SAN", "EURONEXT", "FR", "EUR", "stock", "FR0000120578"),
            FakeWeb._tv_hit("SAN", "NYSE", "US", "USD", "dr", "US05964H1059"),
        ],
        "AAPL": [FakeWeb._tv_hit("AAPL", "NASDAQ", "US", "USD", "stock", "US0378331005")],
        "BRKB": [  # BRK-B, after the Yahoo suffix/hyphen is stripped for the search
            FakeWeb._tv_hit("BRK.B", "NYSE", "US", "USD", "stock", "US05964H1059"),
        ],
        "ASML": [
            FakeWeb._tv_hit("ASML", "EURONEXT", "NL", "EUR", "stock", "NL0010273215"),
            FakeWeb._tv_hit("ASML", "NASDAQ", "US", "USD", "stock", "US0214411001"),
        ],
        "SANT": [],  # nothing
        # Searching by an ISIN: TradingView highlights the match in the ISIN
        # too, not only in the ticker.
        "FR0000120321": [
            {**FakeWeb._tv_hit("OR", "EURONEXT", "FR", "EUR", "stock"), "symbol": "OR", "isin": "<em>FR0000120321</em>"},
        ],
    })
    tv_statuses: list[int] = field(default_factory=list)

    def _file(self, name: str) -> httpx.Response:
        body = self.files.get(name)
        if body is None:
            return httpx.Response(503, text="unavailable")
        if isinstance(body, bytes):
            return httpx.Response(200, content=body, headers={"content-type": "application/zip"})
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
        if host == "registers.esma.europa.eu" and path == "/solr/esma_registers_firds_files/select":
            return self._file("firds_index")
        if host == "firds.esma.europa.eu" and path.startswith("/firds/"):
            return self._file(path.removeprefix("/firds/"))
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
        if host == "symbol-search.tradingview.com" and path == "/symbol_search/v3/":
            assert request.headers.get("origin") == "https://www.tradingview.com", "TV search needs an Origin header"
            if self.tv_statuses:
                status = self.tv_statuses.pop(0)
                return httpx.Response(status, text="rate limited")
            text = request.url.params.get("text", "")
            exchange = request.url.params.get("exchange") or ""
            hits = list(self.tv.get(text, []))
            if exchange:
                hits = [h for h in hits if h.get("source_id") == exchange]
            return httpx.Response(200, json={"symbols_remaining": 0, "symbols": hits})
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

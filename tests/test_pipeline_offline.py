"""Offline end-to-end check of assessment + export with fake LLM and fetcher."""

import json

from gtm.config import ROOT, load_config
from gtm.crawl.playwright_fetcher import FetchedPage, FetchOutcome
from gtm.export.sheets import build_rows, write_csv
from gtm.icp import approve_icp, load_approved_icp
from gtm.llm.base import LLMResult
from gtm.llm.gateway import LLMGateway
from gtm.models import Candidate, EnrichmentOut, FieldEvidence, QualificationOut, TriageOut
from gtm.pipeline import Pipeline
from gtm.store import RunStore

URL = "https://acme-metals.com.sg/about"
TEXT = ("Acme Metals Pte Ltd is an independent physical trader of copper and aluminium. "
        "We supply smelters across Southeast Asia and source cargoes from Africa. Based in Singapore.")


def fe(value, snippet=""):
    return FieldEvidence(value=value, snippet=snippet, url=URL if snippet else "")


ENRICH = EnrichmentOut(
    company_name=fe("Acme Metals Pte Ltd", "Acme Metals Pte Ltd is an independent physical trader"),
    headquarters_country=fe("Singapore", "Based in Singapore"),
    industry=fe("Metals trading", "independent physical trader of copper and aluminium"),
    business_model=fe("Trader", "independent physical trader"),
    commodities=fe("Copper, aluminium", "trader of copper and aluminium"),
    operating_regions=fe("Southeast Asia, Africa", "We supply smelters across Southeast Asia"),
    company_size=fe("unknown"),
    revenue=fe("USD 2bn", "Revenue of USD 2bn"),  # not on page -> must become unknown
    cross_border_trading=fe("Yes", "source cargoes from Africa"),
    parent_company=fe("unknown"),
    missing_information=["company_size"],
)


def qual_json():
    ev = lambda s: [{"url": URL, "snippet": s}]
    return {
        "mandatory": [
            {"criterion": "Active commercial operations", "result": "pass", "rationale": "", "evidence": ev("We supply smelters across Southeast Asia")},
            {"criterion": "Physical commodity trading", "result": "pass", "rationale": "", "evidence": ev("independent physical trader of copper and aluminium")},
        ],
        "exclusions": [{"criterion": "Securities trading only", "result": "pass", "rationale": "", "evidence": []}],
        "criteria": [
            {"criterion": "industry_business_model", "match": "full", "rationale": "", "evidence": ev("independent physical trader")},
            {"criterion": "commodity_portfolio", "match": "full", "rationale": "", "evidence": ev("trader of copper and aluminium")},
            {"criterion": "geographic_market", "match": "full", "rationale": "", "evidence": ev("Based in Singapore")},
            {"criterion": "company_size", "match": "unknown", "rationale": "", "evidence": []},
            {"criterion": "cross_border_operations", "match": "full", "rationale": "", "evidence": ev("source cargoes from Africa")},
            {"criterion": "kyb_service_relevance", "match": "partial", "rationale": "", "evidence": ev("source cargoes from Africa")},
        ],
        "kyb_service_relevance": "Cross-border sourcing from Africa implies counterparty due diligence needs.",
        "matching_rationale": "Singapore-based independent metals trader.",
        "missing_information": ["headcount"],
    }


class FakeClient:
    def __init__(self):
        self.calls = 0

    def structured(self, cfg, system, user, schema):
        self.calls += 1
        if schema is EnrichmentOut:
            return LLMResult(ENRICH.model_dump_json(), 10, 10)
        if schema is QualificationOut:
            if self.calls == 2:  # first qualification attempt: invalid JSON -> gateway must retry
                return LLMResult("{not json", 10, 10)
            return LLMResult(json.dumps(qual_json()), 10, 10)
        return LLMResult(TriageOut(companies=[]).model_dump_json())


class FakeFetcher:
    def fetch_company(self, url):
        return FetchOutcome([FetchedPage(URL, URL, TEXT)], "ok")


def test_assess_one_and_export(tmp_path, monkeypatch):
    cfg = load_config(ROOT / "config" / "run.yaml")
    icp_path = tmp_path / "icp.json"
    icp_path.write_text((ROOT / "config" / "icp.example.json").read_text())
    approve_icp(icp_path, "analyst")
    store = RunStore(tmp_path / "run")
    pipe = Pipeline(cfg, load_approved_icp(icp_path), store)
    fake = FakeClient()
    monkeypatch.setattr(LLMGateway, "client", lambda self, provider: fake)

    cand = Candidate(domain="acme-metals.com.sg", url="https://acme-metals.com.sg", name_guess="Acme", query_id=1)
    store.add_candidate(cand.domain, cand)
    assert pipe._assess_one(FakeFetcher(), cand)

    p = json.loads(store.prospects()[0]["payload"])
    assert p["status"] == "qualified"
    # 30 + 20 + 15 + 0 (unknown size) + 10 + 7.5 = 82.5
    assert p["score"] == 82.5 and p["tier"] == "A" and p["coverage"] == 0.9
    assert p["enrichment"]["revenue"]["value"] == "unknown"  # invented revenue discarded
    assert fake.calls == 3  # enrichment + failed qualification + retry

    tabs = build_rows(store, "run")
    write_csv(tabs, tmp_path / "export")
    row = tabs["Qualified_Prospects"][0]
    assert row["Priority_Tier"] == "A" and row["Sales_Review_Status"] == "Pending"
    assert (tmp_path / "export" / "Qualified_Prospects.csv").exists()



def test_export_uploads_one_google_sheet_per_run(tmp_path, monkeypatch):
    from openpyxl import load_workbook

    from gtm.config import ExportConfig
    from gtm.export import sheets

    run = tmp_path / "20261221T000000Z"
    store = RunStore(run)
    store.set_meta("icp", {"client_alias": "KZ"})
    uploads = []

    def fake_upload(session, xlsx, title, folder_id):
        uploads.append((title, folder_id, load_workbook(xlsx).sheetnames))
        return {"id": "abc", "webViewLink": "https://docs.google.com/spreadsheets/d/abc/edit"}

    monkeypatch.setattr(sheets, "_drive_session", lambda token_file: object())
    monkeypatch.setattr(sheets, "upload_as_google_sheet", fake_upload)
    monkeypatch.setenv("GOOGLE_OAUTH_TOKEN_FILE", "/tmp/token.json")
    monkeypatch.setenv("GOOGLE_DRIVE_FOLDER_ID", "folder123")

    out = sheets.export_run(store, run, ExportConfig())
    assert out.endswith("https://docs.google.com/spreadsheets/d/abc/edit")
    title, folder, tabs = uploads[0]
    assert title == "GTM Prospects - KZ - 20261221T000000Z" and folder == "folder123"
    assert tabs == ["ICP_Profile", "Raw_Prospects", "Qualified_Prospects", "Rejected_Prospects", "Run_Log"]

    assert "already exported" in sheets.export_run(store, run, ExportConfig())
    assert len(uploads) == 1
    sheets.export_run(store, run, ExportConfig(), force=True)
    assert len(uploads) == 2


def test_export_without_google_env_is_local_only(tmp_path, monkeypatch):
    from gtm.config import ExportConfig
    from gtm.export import sheets

    monkeypatch.delenv("GOOGLE_OAUTH_TOKEN_FILE", raising=False)
    store = RunStore(tmp_path / "r")
    assert sheets.export_run(store, tmp_path / "r", ExportConfig()).startswith("csv + xlsx only")
    assert (tmp_path / "r" / "export" / "Qualified_Prospects.csv").exists()

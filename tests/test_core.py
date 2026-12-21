import json
from pathlib import Path

import pytest

from gtm.config import ROOT, ScoringConfig, load_config
from gtm.crawl.extract import pick_subpages, redact_personal
from gtm.domains import is_blocked, prospect_id, registered_domain
from gtm.guard import QueryGuard
from gtm.icp import ICPNotApproved, approve_icp, load_approved_icp
from gtm.models import CriterionMatchOut, GateCheckOut, QualificationOut, Quote
from gtm.scoring import EvidenceChecker, score

WEIGHTS = {
    "industry_business_model": 30, "commodity_portfolio": 20, "geographic_market": 15,
    "company_size": 10, "cross_border_operations": 10, "kyb_service_relevance": 15,
}
PAGE_URL = "https://acme-metals.com.sg/about"
PAGE = (
    "Acme Metals Pte Ltd is an independent physical trader of copper and aluminium. "
    "We supply smelters and fabricators across Southeast Asia, China and the Middle East, "
    "and source cargoes from Africa and South America. Our team of 40 professionals is based in Singapore."
)


# ---------------------------------------------------------------- config / ICP

def test_config_loads_and_weights_sum_to_100():
    cfg = load_config(ROOT / "config" / "run.yaml")
    assert sum(cfg.scoring.weights.values()) == 100
    assert cfg.discovery_provider == "gemini_grounded_search"


def test_icp_requires_approval_and_detects_edits(tmp_path):
    p = tmp_path / "icp.json"
    p.write_text((ROOT / "config" / "icp.example.json").read_text())
    with pytest.raises(ICPNotApproved):
        load_approved_icp(p)
    approve_icp(p, "analyst")
    assert load_approved_icp(p).approval.approved_by == "analyst"
    data = json.loads(p.read_text())
    data["target_regions"].append("Europe")
    p.write_text(json.dumps(data))
    with pytest.raises(ICPNotApproved, match="changed after approval"):
        load_approved_icp(p)


# ---------------------------------------------------------------- guard

def test_guard_blocks_confidential_terms():
    g = QueryGuard(["Kazakh Zinc Holdings", "ACC-99812"])
    assert not g.check("competitors of kazakh zinc holdings singapore").allowed
    assert not g.check("Kazak Zinc Holdings traders").allowed  # fuzzy near-spelling
    assert not g.check("ledger acc-99812").allowed
    assert g.check("independent metals trading companies Singapore").allowed


def test_guard_with_no_terms_allows_everything():
    assert QueryGuard([]).check("anything").allowed


# ---------------------------------------------------------------- domains / crawl

def test_registered_domain_and_blocklist():
    assert registered_domain("https://www.Foo-Trading.com.sg/about?x=1") == "foo-trading.com.sg"
    assert registered_domain("foo.ae") == "foo.ae"
    assert registered_domain("") == ""
    assert is_blocked("sg.linkedin.com")
    assert not is_blocked("acme-metals.com.sg")
    assert prospect_id("a.com") == prospect_id("a.com") != prospect_id("b.com")


def test_pick_subpages_same_domain_priority():
    links = [
        ("/about-us", "About"), ("/products/copper", "Copper"), ("https://other.com/about", "x"),
        ("/contact", "Contact"), ("/brochure.pdf", "About PDF"), ("#top", "top"),
    ]
    picked = pick_subpages("https://acme.com", links, 4)
    assert picked[0] == "https://acme.com/about-us"
    assert "https://acme.com/products/copper" in picked
    assert "https://acme.com/contact" in picked
    assert all("other.com" not in u and not u.endswith(".pdf") for u in picked)


def test_redact_personal():
    out = redact_personal("Email jane.doe@acme.com or call +65 6123 4567 today")
    assert "jane.doe" not in out and "6123" not in out


# ---------------------------------------------------------------- evidence + scoring

def _q(snippet, url=PAGE_URL):
    return [Quote(url=url, snippet=snippet)]


def _qual(**overrides):
    base = dict(
        mandatory=[
            GateCheckOut(criterion="Active commercial operations", result="pass", rationale="",
                         evidence=_q("We supply smelters and fabricators across Southeast Asia")),
            GateCheckOut(criterion="Physical commodity trading", result="pass", rationale="",
                         evidence=_q("independent physical trader of copper and aluminium")),
        ],
        exclusions=[GateCheckOut(criterion="Securities trading only", result="pass", rationale="", evidence=[])],
        criteria=[
            CriterionMatchOut(criterion="industry_business_model", match="full", rationale="",
                              evidence=_q("independent physical trader of copper and aluminium")),
            CriterionMatchOut(criterion="commodity_portfolio", match="partial", rationale="",
                              evidence=_q("physical trader of copper and aluminium")),
            CriterionMatchOut(criterion="geographic_market", match="full", rationale="",
                              evidence=_q("Our team of 40 professionals is based in Singapore")),
            CriterionMatchOut(criterion="company_size", match="full", rationale="",
                              evidence=_q("Our team of 40 professionals")),
            CriterionMatchOut(criterion="cross_border_operations", match="full", rationale="",
                              evidence=_q("source cargoes from Africa and South America")),
            CriterionMatchOut(criterion="kyb_service_relevance", match="partial", rationale="",
                              evidence=_q("source cargoes from Africa and South America")),
        ],
        kyb_service_relevance="x", matching_rationale="x", missing_information=[],
    )
    base.update(overrides)
    return QualificationOut(**base)


def _score(qual):
    checker = EvidenceChecker({PAGE_URL: PAGE})
    return score(qual, "Acme Metals Pte Ltd", checker, ScoringConfig(weights=WEIGHTS))


def test_evidence_checker_exact_fuzzy_and_miscited_page():
    c = EvidenceChecker({PAGE_URL: PAGE, "https://acme-metals.com.sg/": "Home page"})
    assert c.verify(PAGE_URL, "independent  physical trader of COPPER") == PAGE_URL
    assert c.verify("https://acme-metals.com.sg/", "physical trader of copper") == PAGE_URL  # wrong page cited
    assert c.verify(PAGE_URL, "We supply smelter and fabricators across Southeast Asia") == PAGE_URL  # 1-char typo
    assert c.verify(PAGE_URL, "We trade crude oil in Europe and the Americas") is None
    assert c.verify(PAGE_URL, "copper") is None  # too short to count


def test_score_formula_and_tier():
    r = _score(_qual())
    # 30*1 + 20*0.5 + 15*1 + 10*1 + 10*1 + 15*0.5 = 82.5
    assert r.score == 82.5 and r.coverage == 1.0
    assert r.status == "qualified" and r.tier == "A"
    assert r.verification_status == "verified"


def test_unverified_claim_becomes_unknown_and_lowers_score():
    q = _qual()
    q.criteria[0] = CriterionMatchOut(criterion="industry_business_model", match="full", rationale="",
                                      evidence=_q("We are the largest oil major in Asia"))
    r = _score(q)
    assert r.criteria[0].match == "unknown"
    assert r.score == 52.5 and r.coverage == 0.7 and r.tier == "C"
    assert r.verification_status == "partially_verified"


def test_name_alone_is_not_evidence_of_trading():
    q = _qual()
    q.mandatory[1] = GateCheckOut(criterion="Physical commodity trading", result="pass", rationale="",
                                  evidence=_q("Acme Metals Pte Ltd"))
    r = _score(q)
    assert r.status == "needs_verification" and r.tier == ""


def test_verified_mandatory_fail_and_exclusion_reject():
    q = _qual()
    q.mandatory[1] = GateCheckOut(criterion="Physical commodity trading", result="fail", rationale="",
                                  evidence=_q("Our team of 40 professionals is based in Singapore"))
    assert _score(q).status == "rejected"
    q2 = _qual(exclusions=[GateCheckOut(criterion="Securities trading only", result="fail", rationale="",
                                        evidence=_q("independent physical trader of copper"))])
    r2 = _score(q2)
    assert r2.status == "rejected" and "excluded" in r2.rejection_reason


def test_unsupported_exclusion_does_not_reject():
    q = _qual(exclusions=[GateCheckOut(criterion="Securities trading only", result="fail", rationale="", evidence=[])])
    assert _score(q).status == "qualified"

"""Export to CSV (always) and Google Sheets (when configured) (spec FR-08, ARCHITECTURE.md §7).

- Each run builds an .xlsx with all tabs and uploads it to the configured Google Drive folder
  in one Drive API call that converts it to a Google Sheet (no Sheets API needed), using the
  user's OAuth token (GOOGLE_OAUTH_TOKEN_FILE, GOOGLE_DRIVE_FOLDER_ID).
- Upload failures leave CSV and .xlsx in place; re-run `gtm export <run_dir>` to retry.
"""

from __future__ import annotations

import csv
import json
import os
from pathlib import Path

from ..config import ROOT, ExportConfig
from ..store import RunStore

QUALIFIED_COLUMNS = [
    "Prospect_ID", "Company_Name", "Official_Website", "Headquarters_Country", "Industry",
    "Business_Model", "Commodity_Types", "Operating_Regions", "Company_Size", "Cross_Border_Trading",
    "KYB_Service_Relevance", "Similarity_Score", "Priority_Tier", "Matching_Rationale", "Evidence_URL",
    "Verification_Status", "Research_Date", "Sales_Review_Status",
    # Additions beyond spec §3.1, for traceability:
    "Score_Coverage", "Status", "Missing_Information", "Run_ID",
]
REJECTED_COLUMNS = ["Prospect_ID", "Company_Name", "Official_Website", "Rejection_Reason", "Similarity_Score",
                    "Evidence_URL", "Research_Date", "Run_ID"]
RAW_COLUMNS = ["Domain", "Name_Guess", "Query", "Source_URL", "Candidate_Status", "Note", "Run_ID"]


def _val(field: dict) -> str:
    return field.get("value", "unknown")


def build_rows(store: RunStore, run_id: str) -> dict[str, list[dict]]:
    qualified, rejected = [], []
    for row in store.prospects():
        p = json.loads(row["payload"])
        e = p["enrichment"]
        if p["status"] == "rejected":
            rejected.append({
                "Prospect_ID": p["prospect_id"], "Company_Name": p["company_name"], "Official_Website": p["url"],
                "Rejection_Reason": p["rejection_reason"], "Similarity_Score": p["score"],
                "Evidence_URL": " ".join(p["evidence_urls"]), "Research_Date": p["research_date"], "Run_ID": run_id,
            })
            continue
        qualified.append({
            "Prospect_ID": p["prospect_id"],
            "Company_Name": p["company_name"],
            "Official_Website": p["url"],
            "Headquarters_Country": _val(e["headquarters_country"]),
            "Industry": _val(e["industry"]),
            "Business_Model": _val(e["business_model"]),
            "Commodity_Types": _val(e["commodities"]),
            "Operating_Regions": _val(e["operating_regions"]),
            "Company_Size": _val(e["company_size"]),
            "Cross_Border_Trading": _val(e["cross_border_trading"]),
            "KYB_Service_Relevance": p["qualification"]["kyb_service_relevance"],
            "Similarity_Score": p["score"],
            "Priority_Tier": p["tier"] or "Needs verification",
            "Matching_Rationale": p["qualification"]["matching_rationale"],
            "Evidence_URL": " ".join(p["evidence_urls"]),
            "Verification_Status": p["verification_status"],
            "Research_Date": p["research_date"],
            "Sales_Review_Status": "Pending",
            "Score_Coverage": p["coverage"],
            "Status": p["status"],
            "Missing_Information": "; ".join(p["qualification"]["missing_information"] + e["missing_information"]),
            "Run_ID": run_id,
        })
    qualified.sort(key=lambda r: (r["Status"] != "qualified", -float(r["Similarity_Score"])))

    queries = {q["id"]: q["text"] for q in store.queries()}
    raw = []
    for c in store.candidates():
        cand = json.loads(c["payload"])
        raw.append({
            "Domain": c["domain"], "Name_Guess": cand["name_guess"], "Query": queries.get(cand["query_id"], ""),
            "Source_URL": cand["source_url"], "Candidate_Status": c["status"], "Note": c["note"], "Run_ID": run_id,
        })

    icp = store.get_meta("icp", {})
    icp_rows = [{"Field": k, "Value": json.dumps(v) if not isinstance(v, str) else v} for k, v in icp.items()]

    summary = store.get_meta("summary", {})
    log_rows = [{"Run_ID": run_id, "Key": k, "Value": json.dumps(v) if not isinstance(v, str) else v}
                for k, v in summary.items()]
    return {
        "ICP_Profile": icp_rows,
        "Raw_Prospects": raw,
        "Qualified_Prospects": qualified,
        "Rejected_Prospects": rejected,
        "Run_Log": log_rows,
    }


COLUMNS = {
    "ICP_Profile": ["Field", "Value"],
    "Raw_Prospects": RAW_COLUMNS,
    "Qualified_Prospects": QUALIFIED_COLUMNS,
    "Rejected_Prospects": REJECTED_COLUMNS,
    "Run_Log": ["Run_ID", "Key", "Value"],
}


def write_csv(tabs: dict[str, list[dict]], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for tab, rows in tabs.items():
        with open(out_dir / f"{tab}.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS[tab], extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)


def write_xlsx(tabs: dict[str, list[dict]], path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)
    for tab, rows in tabs.items():
        ws = wb.create_sheet(tab)
        ws.append(COLUMNS[tab])
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in rows:
            ws.append(["" if row.get(c) is None else row.get(c) for c in COLUMNS[tab]])
        ws.freeze_panes = "A2"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _describe(e: BaseException) -> str:
    while not str(e) and e.__cause__ is not None:
        e = e.__cause__
    return f"{type(e).__name__}: {e}"[:400]


def _drive_session(token_file: str):
    """Authorized HTTP session from an OAuth authorized-user token file (Drive scope only is enough)."""
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2.credentials import Credentials

    creds = Credentials.from_authorized_user_file(token_file)  # scopes come from the token itself
    if not creds.valid:
        creds.refresh(Request())
        Path(token_file).write_text(creds.to_json())  # keep the refreshed token for the next run
    return AuthorizedSession(creds)


DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
GSHEET_MIME = "application/vnd.google-apps.spreadsheet"


def upload_as_google_sheet(session, xlsx: Path, title: str, folder_id: str) -> dict:
    """One Drive API call: upload the workbook and convert it to a Google Sheet in the folder.

    Needs only the Drive API (no Sheets API). The file is created complete or not at all.
    """
    boundary = "gtm-agent-boundary"
    metadata = json.dumps({"name": title, "mimeType": GSHEET_MIME, "parents": [folder_id]})
    body = (
        f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{metadata}\r\n"
        f"--{boundary}\r\nContent-Type: {XLSX_MIME}\r\n\r\n"
    ).encode() + xlsx.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    r = session.post(
        DRIVE_UPLOAD,
        params={"uploadType": "multipart", "supportsAllDrives": "true", "fields": "id,webViewLink"},
        data=body,
        headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        timeout=120,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Drive upload failed [{r.status_code}]: {r.text[:300]}")
    return r.json()


def export_run(store: RunStore, run_dir: Path, cfg: ExportConfig, force: bool = False) -> str:
    """CSV + .xlsx always; then one new Google Sheet per run in the Drive folder."""
    run_id = run_dir.name
    tabs = build_rows(store, run_id)
    write_csv(tabs, run_dir / "export")
    xlsx = write_xlsx(tabs, run_dir / "export" / f"prospects_{run_id}.xlsx")
    if not cfg.sheets_enabled:
        return f"csv + xlsx only (sheets disabled in config): {xlsx}"
    existing = store.get_meta("google_sheet_url")
    if existing and not force:
        return f"already exported to {existing} (use --force to create another copy)"
    token_file = os.environ.get(cfg.oauth_token_file_env, "")
    if token_file and not Path(token_file).is_absolute():
        token_file = str(ROOT / token_file)  # relative paths in config/.env are from the project root
    folder_id = os.environ.get(cfg.drive_folder_id_env, "")
    if not token_file or not folder_id:
        return f"csv + xlsx only ({cfg.oauth_token_file_env} or {cfg.drive_folder_id_env} not set)"
    icp = store.get_meta("icp", {}) or {}
    title = f"{cfg.title_prefix} - {icp.get('client_alias', 'client')} - {run_id}"
    try:
        f = upload_as_google_sheet(_drive_session(token_file), xlsx, title, folder_id)
    except Exception as e:  # spec §18.1: save locally and retry later
        msg = _describe(e)
        store.log("export", f"Google Sheet upload failed, CSV/xlsx kept: {msg}", "error")
        return f"csv + xlsx only (upload failed: {msg}); retry with: gtm export {run_dir}"
    url = f.get("webViewLink") or f"https://docs.google.com/spreadsheets/d/{f['id']}"
    store.set_meta("google_sheet_id", f["id"])
    store.set_meta("google_sheet_url", url)
    return f"csv + xlsx + google sheet: {url}"

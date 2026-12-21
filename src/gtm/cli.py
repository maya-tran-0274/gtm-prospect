"""CLI: gtm approve | run | export | report."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from dotenv import load_dotenv

from .config import ROOT, load_config
from .export.sheets import export_run
from .icp import ICPNotApproved, approve_icp, load_approved_icp
from .pipeline import Pipeline, new_run_dir
from .store import RunStore

app = typer.Typer(no_args_is_help=True, add_completion=False)
DEFAULT_CONFIG = ROOT / "config" / "run.yaml"


@app.callback()
def _init() -> None:
    load_dotenv(ROOT / "config" / ".env")


@app.command()
def approve(icp_path: Path, by: str = typer.Option(..., "--by", help="Reviewer name")) -> None:
    """Record human approval of an ICP (required before discovery)."""
    icp = approve_icp(icp_path, by)
    typer.echo(f"Approved {icp_path} by {by} (sha256 {icp.approval.icp_sha256[:12]}…)")


@app.command()
def run(
    icp_path: Path = typer.Option(..., "--icp"),
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    resume: Path | None = typer.Option(None, "--resume", help="Existing run dir to continue"),
) -> None:
    """Run the P0 pipeline: queries -> discovery -> crawl -> qualify -> export."""
    cfg = load_config(config)
    try:
        icp = load_approved_icp(icp_path)
    except ICPNotApproved as e:
        typer.echo(f"ERROR: {e}", err=True)
        raise typer.Exit(2)
    run_dir = resume or new_run_dir()
    store = RunStore(run_dir)
    typer.echo(f"Run dir: {run_dir}")
    summary = Pipeline(cfg, icp, store).run()
    result = export_run(store, run_dir, cfg.export)
    _write_report(store, run_dir, summary)
    typer.echo(json.dumps(summary, indent=2))
    typer.echo(f"Export: {result}\nReport: {run_dir / 'report.md'}")


@app.command()
def export(
    run_dir: Path,
    config: Path = typer.Option(DEFAULT_CONFIG, "--config"),
    force: bool = typer.Option(False, "--force", help="Upload another copy even if already exported"),
) -> None:
    """Re-export a finished run (e.g. after a failed upload)."""
    cfg = load_config(config)
    store = RunStore(run_dir)
    typer.echo(export_run(store, run_dir, cfg.export, force=force))


def _write_report(store: RunStore, run_dir: Path, summary: dict) -> None:
    lines = [f"# Run report {run_dir.name}", "", "## Summary", "", "```json", json.dumps(summary, indent=2), "```",
             "", "## Queries", ""]
    for q in store.queries():
        flag = "" if q["allowed"] else " **(blocked by QueryGuard)**"
        lines.append(f"{q['id']}. {q['text']}{flag}")
    lines += ["", "## Prospects", "", "| Company | Domain | Status | Tier | Score | Coverage | Verification |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for p in store.prospects():
        d = json.loads(p["payload"])
        lines.append(f"| {d['company_name']} | {d['domain']} | {d['status']} | {d['tier'] or '-'} | {d['score']} "
                     f"| {d['coverage']} | {d['verification_status']} |")
    lines += ["", "## Events", ""]
    for e in store.events():
        if e["level"] != "info":
            lines.append(f"- [{e['stage']}] {e['level']}: {e['message']}")
    (run_dir / "report.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    app()

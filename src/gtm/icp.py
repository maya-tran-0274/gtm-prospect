"""ICP loading and the human approval gate (spec FR-02)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .models import ICP, Approval


class ICPNotApproved(RuntimeError):
    pass


def icp_content_hash(icp: ICP) -> str:
    body = icp.model_dump(exclude={"approval"})
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def load_icp(path: str | Path) -> ICP:
    return ICP.model_validate_json(Path(path).read_text())


def approve_icp(path: str | Path, approved_by: str) -> ICP:
    icp = load_icp(path)
    icp.approval = Approval(
        approved_by=approved_by,
        approved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        icp_sha256=icp_content_hash(icp),
    )
    Path(path).write_text(icp.model_dump_json(indent=2) + "\n")
    return icp


def load_approved_icp(path: str | Path) -> ICP:
    """Refuse to run discovery on an unapproved or edited-after-approval ICP."""
    icp = load_icp(path)
    if icp.approval is None:
        raise ICPNotApproved(f"{path} has no approval. Review it, then run: gtm approve {path} --by <name>")
    if icp.approval.icp_sha256 != icp_content_hash(icp):
        raise ICPNotApproved(f"{path} changed after approval. Re-review and re-approve it.")
    return icp


def icp_public_view(icp: ICP) -> str:
    """The only ICP representation that is ever placed in prompts."""
    return json.dumps(icp.model_dump(exclude={"approval"}), indent=2)

"""Tools this image adds on top of upstream awx-mcp-server (restricted mode).

Upstream has no way to change an existing project's SCM branch
(awx_project_update only syncs the current ref). awx_project_set_branch PATCHes
scm_branch, which needs the project Admin role in AWX. It is NOT in the default
policy: enable it with `extra_allowed_tools: [awx_project_set_branch]`.
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional

import httpx

SET_BRANCH_TOOL_NAME = "awx_project_set_branch"

SET_BRANCH_TOOL: dict[str, Any] = {
    "name": SET_BRANCH_TOOL_NAME,
    "description": (
        "Change the SCM branch, tag or commit of an existing AWX project "
        "(PATCH scm_branch). Requires project Admin. Does not sync: call "
        "awx_project_update afterwards."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project_id": {"type": "number", "description": "Project ID"},
            "scm_branch": {
                "type": "string",
                "description": "Branch, tag or commit to track (empty string resets to the project's default branch)",
            },
        },
        "required": ["project_id", "scm_branch"],
    },
}

# git ref characters only: no whitespace, no leading dash, no "..".
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,254}$")


def validate_set_branch_args(arguments: Any) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """Return (project_id, scm_branch, error)."""
    if not isinstance(arguments, dict):
        return None, None, "arguments must be an object"
    pid = arguments.get("project_id")
    if isinstance(pid, bool) or not isinstance(pid, (int, float)) or int(pid) != pid or pid < 1:
        return None, None, "project_id must be a positive integer"
    branch = arguments.get("scm_branch")
    if not isinstance(branch, str):
        return None, None, "scm_branch must be a string"
    if branch != "" and (not _REF.match(branch) or ".." in branch):
        return None, None, f"scm_branch {branch!r} is not a valid git ref"
    return int(pid), branch, None


def _awx_base_url() -> str:
    url = os.environ.get("AWX_BASE_URL") or os.environ.get("AWX_URL") or ""
    return url.rstrip("/")


def _awx_auth() -> tuple[dict[str, str], Optional[httpx.BasicAuth]]:
    token = os.environ.get("AWX_TOKEN", "").strip()
    if token:
        return {"Authorization": f"Bearer {token}"}, None
    user = os.environ.get("AWX_USERNAME", "")
    password = os.environ.get("AWX_PASSWORD", "")
    return {}, httpx.BasicAuth(user, password)


async def set_project_branch(project_id: int, scm_branch: str) -> tuple[bool, str]:
    """PATCH the project's scm_branch with the server's own AWX credentials."""
    base = _awx_base_url()
    if not base:
        return False, "AWX_BASE_URL is not configured"
    headers, auth = _awx_auth()
    verify = os.environ.get("AWX_VERIFY_SSL", "true").lower() != "false"
    url = f"{base}/api/v2/projects/{project_id}/"
    async with httpx.AsyncClient(verify=verify, timeout=30.0) as client:
        resp = await client.patch(url, json={"scm_branch": scm_branch}, headers=headers, auth=auth)
    if resp.status_code == 403:
        return False, f"AWX denied the change on project {project_id} (HTTP 403): the AWX user needs the project Admin role"
    if resp.status_code == 404:
        return False, f"Project {project_id} not found (or not visible to the AWX user)"
    if resp.status_code >= 400:
        return False, f"AWX returned HTTP {resp.status_code}: {resp.text[:300]}"
    data = resp.json()
    return True, (
        f"Project {project_id} ({data.get('name')}) scm_branch is now "
        f"{data.get('scm_branch')!r}. Run awx_project_update to sync."
    )

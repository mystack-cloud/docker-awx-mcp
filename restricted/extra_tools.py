"""Tools this image adds on top of upstream awx-mcp-server (restricted mode).

Upstream cannot change an existing project's branch (awx_project_update only
syncs the current ref) and its awx_template_create has no credentials,
notifications, launch prompts or grants. The tools here fill those gaps with the
server's own AWX credentials. None of them is in the default policy: enable each
with `extra_allowed_tools`.

  awx_project_set_branch         PATCH a project's scm_branch (project Admin)
  awx_master_template_create     master job template "_name": inventory + project
  awx_account_template_create    account job template: inventory + project +
                                 machine and vault credentials (+ notifications,
                                 execute grant for the account's API user)
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

import httpx

SET_BRANCH_TOOL_NAME = "awx_project_set_branch"
MASTER_TEMPLATE_TOOL_NAME = "awx_master_template_create"
ACCOUNT_TEMPLATE_TOOL_NAME = "awx_account_template_create"

# git ref characters only: no whitespace, no leading dash, no "..".
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,254}$")
# Master templates start with "_" (e.g. _postgresql-cluster); account templates
# are "<org>-<account>_<name>" and never do.
_MASTER_NAME = re.compile(r"^_[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
_ACCOUNT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
_USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,149}$")

# Convention of the existing templates (customer-infra copies the master): the
# API launches with limit/tags/variables, so those prompts are on, and jobs of
# one template may run side by side.
TEMPLATE_DEFAULTS: dict[str, Any] = {
    "job_type": "run",
    "allow_simultaneous": True,
    "ask_variables_on_launch": True,
    "ask_limit_on_launch": True,
    "ask_tags_on_launch": True,
    "ask_skip_tags_on_launch": True,
}

_OPTION_TYPES: dict[str, Any] = {
    "description": str,
    "limit": str,
    "job_tags": str,
    "skip_tags": str,
    "job_type": ("run", "check"),
    "verbosity": (0, 5),
    "forks": (0, 10000),
    "timeout": (0, 1000000),
    "become_enabled": bool,
    "allow_simultaneous": bool,
    "extra_vars": dict,
    "ask_variables_on_launch": bool,
    "ask_limit_on_launch": bool,
    "ask_tags_on_launch": bool,
    "ask_skip_tags_on_launch": bool,
    "ask_job_type_on_launch": bool,
    "ask_verbosity_on_launch": bool,
    "ask_diff_mode_on_launch": bool,
    "ask_scm_branch_on_launch": bool,
}

OPTIONS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Optional template settings: description, limit, job_tags, skip_tags, "
        "job_type (run|check), verbosity (0-5), forks, timeout, become_enabled, "
        "allow_simultaneous, extra_vars (object) and the ask_*_on_launch flags "
        "(variables, limit, tags, skip_tags, job_type, verbosity, diff_mode, "
        "scm_branch). Defaults follow the existing templates: allow_simultaneous "
        "and ask variables/limit/tags/skip_tags on launch are true."
    ),
    "properties": {k: {} for k in _OPTION_TYPES},
    "additionalProperties": False,
}


def _id_schema(description: str) -> dict[str, Any]:
    return {"type": "number", "description": description}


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
            "project_id": _id_schema("Project ID"),
            "scm_branch": {
                "type": "string",
                "description": "Branch, tag or commit to track (empty string resets to the project's default branch)",
            },
        },
        "required": ["project_id", "scm_branch"],
    },
}

MASTER_TEMPLATE_TOOL: dict[str, Any] = {
    "name": MASTER_TEMPLATE_TOOL_NAME,
    "description": (
        "Create a MASTER job template (name starts with '_', e.g. _redis-cluster). "
        "A master template needs an inventory and a project and carries no "
        "credentials; account templates are later copied from it. Requires "
        "template-create rights in the project's organization."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Template name, must start with '_'"},
            "inventory": _id_schema("Inventory ID"),
            "project": _id_schema("Project ID"),
            "playbook": {"type": "string", "description": "Playbook path in the project, e.g. plays/redis_cluster.yml"},
            "options": OPTIONS_SCHEMA,
        },
        "required": ["name", "inventory", "project", "playbook"],
    },
}

ACCOUNT_TEMPLATE_TOOL: dict[str, Any] = {
    "name": ACCOUNT_TEMPLATE_TOOL_NAME,
    "description": (
        "Create an ACCOUNT job template (name must not start with '_', e.g. "
        "<org>-<account>_redis-cluster). Requires the account's inventory, "
        "project, machine (ssh) credential and vault credential, all in the same "
        "organization. Optionally attaches notification templates and grants the "
        "account's API user the execute role. Rolls the template back if a later "
        "step fails."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Template name, must not start with '_'"},
            "inventory": _id_schema("Account inventory ID"),
            "project": _id_schema("Account project ID"),
            "playbook": {"type": "string", "description": "Playbook path in the project"},
            "machine_credential": _id_schema("Machine (ssh) credential ID"),
            "vault_credential": _id_schema("Vault credential ID"),
            "notification_templates": {
                "type": "array",
                "items": {"type": "number"},
                "description": "Notification template IDs attached to started, success and error",
            },
            "grant_execute_to": {
                "type": "string",
                "description": "AWX username (the account's API user) to grant the execute role on the template",
            },
            "options": OPTIONS_SCHEMA,
        },
        "required": ["name", "inventory", "project", "playbook", "machine_credential", "vault_credential"],
    },
}

EXTRA_TOOLS: list[dict[str, Any]] = [SET_BRANCH_TOOL, MASTER_TEMPLATE_TOOL, ACCOUNT_TEMPLATE_TOOL]
EXTRA_TOOL_NAMES = {t["name"] for t in EXTRA_TOOLS}


# --- validation ---------------------------------------------------------------


def _is_pos_int(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and int(v) == v and v >= 1


def validate_set_branch_args(arguments: Any) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """Return (project_id, scm_branch, error)."""
    if not isinstance(arguments, dict):
        return None, None, "arguments must be an object"
    pid = arguments.get("project_id")
    if not _is_pos_int(pid):
        return None, None, "project_id must be a positive integer"
    branch = arguments.get("scm_branch")
    if not isinstance(branch, str):
        return None, None, "scm_branch must be a string"
    if branch != "" and (not _REF.match(branch) or ".." in branch):
        return None, None, f"scm_branch {branch!r} is not a valid git ref"
    return int(pid), branch, None


def validate_options(options: Any) -> tuple[dict[str, Any], Optional[str]]:
    """Whitelist-check the options object; returns the payload fields."""
    if options is None:
        return {}, None
    if not isinstance(options, dict):
        return {}, "options must be an object"
    out: dict[str, Any] = {}
    for key, value in options.items():
        rule = _OPTION_TYPES.get(key)
        if rule is None:
            return {}, f"unknown option {key!r}"
        if rule is bool or rule is str or rule is dict:
            ok = isinstance(value, rule) and not (rule is not bool and isinstance(value, bool))
            if not ok:
                return {}, f"option {key} must be of type {rule.__name__}"
        elif isinstance(rule[0], str):
            if value not in rule:
                return {}, f"option {key} must be one of {list(rule)}"
        else:
            lo, hi = rule
            if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
                return {}, f"option {key} must be an integer between {lo} and {hi}"
        out[key] = value
    return out, None


def _common_template_args(arguments: Any, name_re: re.Pattern, name_rule: str) -> tuple[dict[str, Any], Optional[str]]:
    """Validate name/inventory/project/playbook/options; return the POST payload."""
    if not isinstance(arguments, dict):
        return {}, "arguments must be an object"
    name = arguments.get("name")
    if not isinstance(name, str) or not name_re.match(name):
        return {}, f"name {name!r} is invalid: {name_rule}"
    for key in ("inventory", "project"):
        if not _is_pos_int(arguments.get(key)):
            return {}, f"{key} must be a positive integer ID"
    playbook = arguments.get("playbook")
    if not isinstance(playbook, str) or not playbook or playbook.startswith("/") or ".." in playbook.split("/"):
        return {}, "playbook must be a relative path inside the project"
    options, err = validate_options(arguments.get("options"))
    if err:
        return {}, err
    payload: dict[str, Any] = {**TEMPLATE_DEFAULTS, **options}
    if "extra_vars" in payload:
        payload["extra_vars"] = json.dumps(payload["extra_vars"])
    payload.update(
        name=name,
        inventory=int(arguments["inventory"]),
        project=int(arguments["project"]),
        playbook=playbook,
    )
    return payload, None


def validate_master_template_args(arguments: Any) -> tuple[dict[str, Any], Optional[str]]:
    return _common_template_args(arguments, _MASTER_NAME, "a master template name starts with '_' (e.g. _redis-cluster)")


def validate_account_template_args(arguments: Any) -> tuple[dict[str, Any], Optional[str]]:
    """Return (spec, error); spec = {payload, machine, vault, notifications, grant_to}."""
    payload, err = _common_template_args(
        arguments, _ACCOUNT_NAME, "an account template name must not start with '_' (use <org>-<account>_<name>)"
    )
    if err:
        return {}, err
    for key in ("machine_credential", "vault_credential"):
        if not _is_pos_int(arguments.get(key)):
            return {}, f"{key} must be a positive integer ID (account templates need a machine and a vault credential)"
    if int(arguments["machine_credential"]) == int(arguments["vault_credential"]):
        return {}, "machine_credential and vault_credential must be different credentials"
    notifications = arguments.get("notification_templates") or []
    if not isinstance(notifications, list) or not all(_is_pos_int(n) for n in notifications):
        return {}, "notification_templates must be a list of positive integer IDs"
    grant_to = arguments.get("grant_execute_to")
    if grant_to is not None and (not isinstance(grant_to, str) or not _USERNAME.match(grant_to)):
        return {}, "grant_execute_to must be an AWX username"
    return {
        "payload": payload,
        "machine": int(arguments["machine_credential"]),
        "vault": int(arguments["vault_credential"]),
        "notifications": sorted({int(n) for n in notifications}),
        "grant_to": grant_to,
    }, None


# --- AWX access -----------------------------------------------------------------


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


class AwxError(Exception):
    """A failed AWX call, with a message safe to show to the MCP client."""


class _Awx:
    """Minimal AWX REST client using the server's own credentials."""

    async def __aenter__(self) -> "_Awx":
        self.base = _awx_base_url()
        if not self.base:
            raise AwxError("AWX_BASE_URL is not configured")
        self.headers, self.auth = _awx_auth()
        verify = os.environ.get("AWX_VERIFY_SSL", "true").lower() != "false"
        self.client = httpx.AsyncClient(verify=verify, timeout=30.0)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.client.aclose()

    async def request(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 204)) -> Any:
        resp = await self.client.request(
            method, f"{self.base}/api/v2/{path}", json=body, headers=self.headers, auth=self.auth
        )
        if resp.status_code in ok:
            try:
                return resp.json() if resp.content else {}
            except ValueError:
                return {}
        what = f"{method} {path}"
        if resp.status_code == 403:
            raise AwxError(f"AWX denied {what} (HTTP 403): the AWX user lacks the required role")
        if resp.status_code == 404:
            raise AwxError(f"{what}: not found (or not visible to the AWX user)")
        raise AwxError(f"AWX returned HTTP {resp.status_code} for {what}: {resp.text[:300]}")


# --- handlers ---------------------------------------------------------------------


async def set_project_branch(project_id: int, scm_branch: str) -> tuple[bool, str]:
    """PATCH the project's scm_branch with the server's own AWX credentials."""
    try:
        async with _Awx() as awx:
            try:
                data = await awx.request("PATCH", f"projects/{project_id}/", {"scm_branch": scm_branch})
            except AwxError as exc:
                if "HTTP 403" in str(exc):
                    return False, f"AWX denied the change on project {project_id} (HTTP 403): the AWX user needs the project Admin role"
                if "not found" in str(exc):
                    return False, f"Project {project_id} not found (or not visible to the AWX user)"
                raise
    except AwxError as exc:
        return False, str(exc)
    return True, (
        f"Project {project_id} ({data.get('name')}) scm_branch is now "
        f"{data.get('scm_branch')!r}. Run awx_project_update to sync."
    )


async def create_master_template(payload: dict[str, Any]) -> tuple[bool, str]:
    try:
        async with _Awx() as awx:
            jt = await awx.request("POST", "job_templates/", payload)
    except AwxError as exc:
        return False, str(exc)
    return True, (
        f"Master job template {jt.get('name')!r} created (ID {jt.get('id')}, organization "
        f"{jt.get('organization')}): project {jt.get('project')}, inventory {jt.get('inventory')}, "
        f"playbook {jt.get('playbook')}."
    )


async def _kind(awx: _Awx, cred_id: int) -> tuple[str, Any, str]:
    cred = await awx.request("GET", f"credentials/{cred_id}/")
    kind = cred.get("kind") or ((cred.get("summary_fields") or {}).get("credential_type") or {}).get("kind") or ""
    return kind, cred.get("organization"), cred.get("name", str(cred_id))


async def create_account_template(spec: dict[str, Any]) -> tuple[bool, str]:
    payload = spec["payload"]
    created_id: Optional[int] = None
    try:
        async with _Awx() as awx:
            inv = await awx.request("GET", f"inventories/{payload['inventory']}/")
            proj = await awx.request("GET", f"projects/{payload['project']}/")
            m_kind, m_org, m_name = await _kind(awx, spec["machine"])
            v_kind, v_org, v_name = await _kind(awx, spec["vault"])
            if m_kind != "ssh":
                return False, f"machine_credential {m_name!r} is of kind {m_kind!r}, expected a machine (ssh) credential"
            if v_kind != "vault":
                return False, f"vault_credential {v_name!r} is of kind {v_kind!r}, expected a vault credential"
            orgs = {
                "inventory": inv.get("organization"),
                "project": proj.get("organization"),
                "machine credential": m_org,
                "vault credential": v_org,
            }
            if None in orgs.values() or len(set(orgs.values())) != 1:
                return False, f"account template parts must all belong to one organization, got {orgs}"

            try:
                jt = await awx.request("POST", "job_templates/", payload)
                created_id = jt["id"]
                for cid in (spec["machine"], spec["vault"]):
                    await awx.request("POST", f"job_templates/{created_id}/credentials/", {"id": cid})
                for event in ("started", "success", "error"):
                    for nid in spec["notifications"]:
                        await awx.request("POST", f"job_templates/{created_id}/notification_templates_{event}/", {"id": nid})
                granted = ""
                if spec["grant_to"]:
                    users = await awx.request("GET", f"users/?username={spec['grant_to']}")
                    found = [u for u in users.get("results", []) if u.get("username") == spec["grant_to"]]
                    if not found:
                        raise AwxError(f"AWX user {spec['grant_to']!r} not found")
                    role = (jt.get("summary_fields") or {}).get("object_roles", {}).get("execute_role", {}).get("id")
                    if not role:
                        raise AwxError("execute role of the new template not found")
                    await awx.request("POST", f"users/{found[0]['id']}/roles/", {"id": role})
                    granted = f", execute granted to {spec['grant_to']}"
            except Exception as exc:
                if created_id is not None:
                    try:
                        await awx.request("DELETE", f"job_templates/{created_id}/")
                        rolled = f" The template {created_id} was rolled back."
                    except Exception:
                        rolled = f" Rollback FAILED: delete job template {created_id} manually."
                else:
                    rolled = ""
                raise AwxError(f"{exc}{rolled}") from exc
    except AwxError as exc:
        return False, str(exc)
    return True, (
        f"Account job template {jt.get('name')!r} created (ID {created_id}, organization "
        f"{jt.get('organization')}): project {payload['project']}, inventory {payload['inventory']}, "
        f"credentials machine {spec['machine']} + vault {spec['vault']}, "
        f"{len(spec['notifications'])} notification template(s){granted}."
    )


async def call_extra_tool(name: str, arguments: Any) -> tuple[bool, str]:
    """Validate and run one of EXTRA_TOOLS; returns (ok, text)."""
    try:
        if name == SET_BRANCH_TOOL_NAME:
            project_id, branch, err = validate_set_branch_args(arguments)
            if err:
                return False, err
            return await set_project_branch(project_id, branch)  # type: ignore[arg-type]
        if name == MASTER_TEMPLATE_TOOL_NAME:
            payload, err = validate_master_template_args(arguments)
            return (False, err) if err else await create_master_template(payload)
        if name == ACCOUNT_TEMPLATE_TOOL_NAME:
            spec, err = validate_account_template_args(arguments)
            return (False, err) if err else await create_account_template(spec)
    except httpx.HTTPError as exc:  # network/TLS errors
        return False, f"Request to AWX failed: {exc}"
    return False, f"Unknown tool {name!r}"

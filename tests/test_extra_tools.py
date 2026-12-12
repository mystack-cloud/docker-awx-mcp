#!/usr/bin/env python3
"""Tests for awx_project_set_branch (no AWX needed)."""

import asyncio
import os
import unittest
from unittest import mock

import httpx

from restricted.extra_tools import (
    ACCOUNT_TEMPLATE_TOOL_NAME,
    EXTRA_TOOL_NAMES,
    MASTER_TEMPLATE_TOOL_NAME,
    SET_BRANCH_TOOL_NAME,
    call_extra_tool,
    set_project_branch,
    validate_account_template_args,
    validate_master_template_args,
    validate_options,
    validate_set_branch_args,
)
from restricted.policy import McpPolicy, default_policy
from restricted.server import _filter_tools_list_result


class ValidateTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(validate_set_branch_args({"project_id": 7, "scm_branch": "feat/x-1"}), (7, "feat/x-1", None))
        self.assertEqual(validate_set_branch_args({"project_id": 7.0, "scm_branch": ""})[2], None)

    def test_invalid(self):
        for args in (
            None,
            {"project_id": 0, "scm_branch": "main"},
            {"project_id": True, "scm_branch": "main"},
            {"project_id": 1.5, "scm_branch": "main"},
            {"project_id": 1},
            {"project_id": 1, "scm_branch": "-rf"},
            {"project_id": 1, "scm_branch": "a b"},
            {"project_id": 1, "scm_branch": "a..b"},
            {"project_id": 1, "scm_branch": "x;rm"},
        ):
            self.assertIsNotNone(validate_set_branch_args(args)[2], args)


class PolicyTests(unittest.TestCase):
    TOOLS = [{"name": "awx_jobs_list"}, {"name": "awx_project_update"}]

    def test_hidden_by_default(self):
        out = _filter_tools_list_result({"result": {"tools": list(self.TOOLS)}}, default_policy())
        self.assertNotIn(SET_BRANCH_TOOL_NAME, [t["name"] for t in out["result"]["tools"]])
        self.assertFalse(default_policy().is_tool_allowed(SET_BRANCH_TOOL_NAME))

    def test_listed_when_allowed(self):
        p = McpPolicy(allowed_tool_patterns=["awx_jobs_list"], extra_allowed_tools=[SET_BRANCH_TOOL_NAME])
        out = _filter_tools_list_result({"result": {"tools": list(self.TOOLS)}}, p)
        self.assertEqual([t["name"] for t in out["result"]["tools"]], ["awx_jobs_list", SET_BRANCH_TOOL_NAME])


class PatchTests(unittest.TestCase):
    ENV = {"AWX_BASE_URL": "https://awx.example/", "AWX_USERNAME": "u", "AWX_PASSWORD": "p"}

    def _run(self, handler):
        transport = httpx.MockTransport(handler)
        real = httpx.AsyncClient
        with mock.patch.dict(os.environ, self.ENV), mock.patch(
            "restricted.extra_tools.httpx.AsyncClient", lambda **kw: real(transport=transport, **kw)
        ):
            return asyncio.run(set_project_branch(5, "feat/x"))

    def test_success(self):
        seen = {}

        def handler(req):
            seen["m"], seen["u"], seen["b"] = req.method, str(req.url), req.content
            return httpx.Response(200, json={"name": "p", "scm_branch": "feat/x"})

        ok, text = self._run(handler)
        self.assertTrue(ok)
        self.assertEqual((seen["m"], seen["u"]), ("PATCH", "https://awx.example/api/v2/projects/5/"))
        self.assertEqual(seen["b"], b'{"scm_branch":"feat/x"}')

    def test_forbidden(self):
        ok, text = self._run(lambda r: httpx.Response(403, json={}))
        self.assertFalse(ok)
        self.assertIn("Admin", text)


MASTER_ARGS = {"name": "_redis-cluster", "inventory": 2, "project": 8, "playbook": "plays/redis_cluster.yml"}
ACCOUNT_ARGS = {
    "name": "org_x-acc_y_redis-cluster", "inventory": 44, "project": 152, "playbook": "plays/redis_cluster.yml",
    "machine_credential": 10, "vault_credential": 11, "notification_templates": [5, 6], "grant_execute_to": "org_x-acc_y-api",
}


class TemplateValidationTests(unittest.TestCase):
    def test_all_extra_tools_hidden_by_default(self):
        for name in EXTRA_TOOL_NAMES:
            self.assertFalse(default_policy().is_tool_allowed(name), name)

    def test_master_ok_applies_defaults(self):
        payload, err = validate_master_template_args(MASTER_ARGS)
        self.assertIsNone(err)
        self.assertEqual((payload["name"], payload["inventory"], payload["project"]), ("_redis-cluster", 2, 8))
        for flag in ("ask_variables_on_launch", "ask_limit_on_launch", "ask_tags_on_launch", "ask_skip_tags_on_launch", "allow_simultaneous"):
            self.assertTrue(payload[flag], flag)

    def test_master_rejects(self):
        for patch in ({"name": "redis"}, {"name": "org_x_redis"}, {"inventory": None}, {"project": 0}, {"playbook": "/etc/x"}, {"playbook": "../x.yml"}, {"playbook": ""}):
            self.assertIsNotNone(validate_master_template_args({**MASTER_ARGS, **patch})[1], patch)

    def test_account_ok(self):
        spec, err = validate_account_template_args(ACCOUNT_ARGS)
        self.assertIsNone(err)
        self.assertEqual((spec["machine"], spec["vault"], spec["notifications"], spec["grant_to"]), (10, 11, [5, 6], "org_x-acc_y-api"))

    def test_account_needs_both_credentials_and_no_underscore(self):
        for patch in ({"name": "_redis"}, {"machine_credential": None}, {"vault_credential": None}, {"vault_credential": 10}, {"notification_templates": ["a"]}, {"grant_execute_to": "a b"}):
            self.assertIsNotNone(validate_account_template_args({**ACCOUNT_ARGS, **patch})[1], patch)
        args = {k: v for k, v in ACCOUNT_ARGS.items() if k != "machine_credential"}
        self.assertIsNotNone(validate_account_template_args(args)[1])

    def test_options(self):
        self.assertEqual(validate_options({"limit": "h1", "verbosity": 2, "extra_vars": {"a": 1}})[1], None)
        for bad in ({"nope": 1}, {"verbosity": 9}, {"verbosity": True}, {"job_type": "x"}, {"become_enabled": "yes"}, {"limit": 3}, "x"):
            self.assertIsNotNone(validate_options(bad)[1], bad)
        payload, _ = validate_master_template_args({**MASTER_ARGS, "options": {"extra_vars": {"a": 1}, "ask_limit_on_launch": False}})
        self.assertEqual(payload["extra_vars"], '{"a": 1}')
        self.assertFalse(payload["ask_limit_on_launch"])


class FakeAwx:
    """Records requests; `fail` maps 'METHOD path' to a status code."""

    def __init__(self, inv_org=14, proj_org=14, m=("ssh", 14), v=("vault", 14), fail=None):
        self.calls, self.fail = [], fail or {}
        self.creds = {10: m, 11: v}
        self.inv_org, self.proj_org = inv_org, proj_org

    def __call__(self, req):
        path = req.url.path.split("/api/v2/")[1]
        key = f"{req.method} {path}"
        self.calls.append((key, req.content))
        if key in self.fail:
            return httpx.Response(self.fail[key], json={"detail": "x"})
        if req.method == "GET" and path == "inventories/44/":
            return httpx.Response(200, json={"organization": self.inv_org})
        if req.method == "GET" and path == "projects/152/":
            return httpx.Response(200, json={"organization": self.proj_org})
        if req.method == "GET" and path.startswith("credentials/"):
            kind, org = self.creds[int(path.split("/")[1])]
            return httpx.Response(200, json={"name": "c", "kind": kind, "organization": org})
        if req.method == "GET" and path.startswith("users/"):
            return httpx.Response(200, json={"results": [{"id": 7, "username": "org_x-acc_y-api"}]})
        if req.method == "POST" and path == "job_templates/":
            return httpx.Response(201, json={"id": 900, "name": "t", "organization": 14, "summary_fields": {"object_roles": {"execute_role": {"id": 55}}}})
        return httpx.Response(204 if req.method == "DELETE" else 201, json={})

    def keys(self):
        return [k for k, _ in self.calls]


class CreateFlowTests(unittest.TestCase):
    ENV = {"AWX_BASE_URL": "https://awx.example", "AWX_USERNAME": "u", "AWX_PASSWORD": "p"}

    def _run(self, fake, name, args):
        real = httpx.AsyncClient
        with mock.patch.dict(os.environ, self.ENV), mock.patch(
            "restricted.extra_tools.httpx.AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake), **kw)
        ):
            return asyncio.run(call_extra_tool(name, args))

    def test_master_posts_one_template(self):
        fake = FakeAwx()
        ok, text = self._run(fake, MASTER_TEMPLATE_TOOL_NAME, MASTER_ARGS)
        self.assertTrue(ok, text)
        self.assertEqual(fake.keys(), ["POST job_templates/"])

    def test_master_invalid_never_calls_awx(self):
        fake = FakeAwx()
        ok, _ = self._run(fake, MASTER_TEMPLATE_TOOL_NAME, {**MASTER_ARGS, "name": "nope"})
        self.assertFalse(ok)
        self.assertEqual(fake.calls, [])

    def test_account_full_flow(self):
        fake = FakeAwx()
        ok, text = self._run(fake, ACCOUNT_TEMPLATE_TOOL_NAME, ACCOUNT_ARGS)
        self.assertTrue(ok, text)
        k = fake.keys()
        self.assertEqual(k.count("POST job_templates/900/credentials/"), 2)
        for ev in ("started", "success", "error"):
            self.assertEqual(k.count(f"POST job_templates/900/notification_templates_{ev}/"), 2)
        self.assertIn("POST users/7/roles/", k)
        self.assertNotIn("DELETE job_templates/900/", k)

    def test_account_wrong_credential_kind(self):
        fake = FakeAwx(m=("vault", 14))
        ok, text = self._run(fake, ACCOUNT_TEMPLATE_TOOL_NAME, ACCOUNT_ARGS)
        self.assertFalse(ok)
        self.assertIn("machine", text)
        self.assertNotIn("POST job_templates/", fake.keys())

    def test_account_organization_mismatch(self):
        fake = FakeAwx(v=("vault", 3))
        ok, text = self._run(fake, ACCOUNT_TEMPLATE_TOOL_NAME, ACCOUNT_ARGS)
        self.assertFalse(ok)
        self.assertIn("one organization", text)
        self.assertNotIn("POST job_templates/", fake.keys())

    def test_account_rolls_back_on_failure(self):
        fake = FakeAwx(fail={"POST job_templates/900/credentials/": 400})
        ok, text = self._run(fake, ACCOUNT_TEMPLATE_TOOL_NAME, ACCOUNT_ARGS)
        self.assertFalse(ok)
        self.assertIn("rolled back", text)
        self.assertIn("DELETE job_templates/900/", fake.keys())

    def test_account_403_is_reported(self):
        fake = FakeAwx(fail={"POST job_templates/": 403})
        ok, text = self._run(fake, ACCOUNT_TEMPLATE_TOOL_NAME, ACCOUNT_ARGS)
        self.assertFalse(ok)
        self.assertIn("403", text)


if __name__ == "__main__":
    unittest.main()

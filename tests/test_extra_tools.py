#!/usr/bin/env python3
"""Tests for awx_project_set_branch (no AWX needed)."""

import asyncio
import os
import unittest
from unittest import mock

import httpx

from restricted.extra_tools import SET_BRANCH_TOOL_NAME, set_project_branch, validate_set_branch_args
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


if __name__ == "__main__":
    unittest.main()

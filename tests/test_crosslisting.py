import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from canvas_mcp import server
from canvas_mcp import crosslisting as x


class CrosslistingTests(unittest.TestCase):
    def setUp(self):
        self.target = dict(account_id=2, root_account_id=1, term_id=3, parent_course_id=10,
                           home_course_id=20, section_id=22, students=0,
                           parent_members=[dict(section_id=11, home_course_id=10, students=2)])
        self.rows = {10: [dict(id=11, course_id=10, nonxlist_course_id=None, total_students=2)],
                     20: [dict(id=22, course_id=20, nonxlist_course_id=None, total_students=0)]}
        self.policy = {"enabled": True, x.POLICY_KEY: []}
        self.courses = {i: dict(id=i, account_id=2, root_account_id=1, enrollment_term_id=3,
                               workflow_state="unpublished") for i in self.rows}
        self.patch("canvas_base_url", return_value="https://canvas.example.edu")
        self.patch("api_get", side_effect=lambda path: self.courses[int(path.split("/")[-1])])
        self.patch("provisioning_list", side_effect=lambda path, query: self.rows[int(path.split("/")[-2])])
        self.writer = self.patch("request_api", side_effect=self.move)
        self.patch("write_policy", return_value=self.policy)

    def patch(self, name, **kwargs):
        mock = patch.object(server, name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def move(self, method, path):
        source, dest = (20, 10) if method == "POST" else (10, 20)
        row = self.rows[source].pop()
        row.update(course_id=dest, nonxlist_course_id=20 if dest == 10 else None)
        self.rows[dest].append(row)

    def approved(self, undo=False):
        name = "uncrosslist" if undo else "crosslist"
        p = server.call_tool("canvas_preview_section_" + name, self.target)
        self.policy[x.POLICY_KEY].append(p["approval_fingerprint"])
        return self.target | {"confirmation": p["confirmation"]}

    def test_move_repeat_and_separate_undo(self):
        args = self.approved()
        self.assertTrue(server.call_tool("canvas_crosslist_section", args)["verified"])
        self.writer.assert_called_once_with("POST", "/api/v1/sections/22/crosslist/10")
        self.assertFalse(server.call_tool("canvas_crosslist_section", args)["changed"])
        with self.assertRaises(PermissionError):
            server.call_tool("canvas_uncrosslist_section", args)
        undo = self.approved(True)
        self.assertTrue(server.call_tool("canvas_uncrosslist_section", undo)["verified"])
        self.writer.assert_called_with("DELETE", "/api/v1/sections/22/crosslist")
        self.assertEqual(self.writer.call_count, 2)

    def test_requires_matching_policy_origin_confirmation_and_live_state(self):
        args = self.approved()
        for field, value in [("root_account_id", 99), ("term_id", 4), ("home_course_id", 88),
                             ("students", 8), ("section_id", 23), ("confirmation", "old")]:
            with self.subTest(field=field), self.assertRaises(PermissionError):
                server.call_tool("canvas_crosslist_section", args | {field: value})
        with patch.object(server, "canvas_base_url", return_value="https://other.example.edu"), self.assertRaises(PermissionError):
            server.call_tool("canvas_crosslist_section", args)
        self.policy["enabled"] = False
        with self.assertRaises(PermissionError):
            server.call_tool("canvas_crosslist_section", args)
        self.policy["enabled"] = True
        self.rows[20][0]["total_students"] = 1
        with self.assertRaises(ValueError):
            server.call_tool("canvas_crosslist_section", args)
        self.writer.assert_not_called()

    def test_refuses_mixed_term_account_extra_member_or_wrong_origin(self):
        args = self.approved()
        for field in ("enrollment_term_id", "account_id", "root_account_id"):
            with patch.dict(self.courses[20], {field: 99}), self.assertRaises(ValueError):
                server.call_tool("canvas_crosslist_section", args)
        for source in (10, 20):
            self.rows[source].append(dict(id=44, course_id=source, nonxlist_course_id=None, total_students=0))
            with self.assertRaises(ValueError):
                server.call_tool("canvas_crosslist_section", args)
            self.rows[source].pop()
        self.rows[20][0]["nonxlist_course_id"] = 42
        with self.assertRaises(ValueError):
            server.call_tool("canvas_crosslist_section", args)
        self.writer.assert_not_called()

    def test_rejects_invalid_targets_and_uncertain_result(self):
        for k, v in (("students", True), ("section_id", 11), ("home_course_id", 10), ("parent_members", []),
                     ("parent_members", self.target["parent_members"] * 2), ("path", "/arbitrary")):
            with self.assertRaises(ValueError):
                server.call_tool("canvas_preview_section_crosslist", self.target | {k: v})
        args = self.approved()
        self.writer.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "before any retry"):
            server.call_tool("canvas_crosslist_section", args)
        self.writer.assert_called_once()

    def test_multiple_children_and_registration(self):
        self.rows[10].append(dict(id=33, course_id=10, nonxlist_course_id=30, total_students=4))
        self.target["parent_members"].append(dict(section_id=33, home_course_id=30, students=4))
        previous = copy.deepcopy(self.rows[10])
        self.assertTrue(server.call_tool("canvas_crosslist_section", self.approved())["changed"])
        self.assertEqual(previous, self.rows[10][:-1])
        for tool in x.tools():
            self.assertIn(tool, server.TOOLS)
            self.assertEqual(tool["annotations"]["destructiveHint"], x.OPERATIONS[tool["name"]][1])


class PolicyTests(unittest.TestCase):
    def test_policy_migration_and_exact_grants(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "policy.json")
            path.touch(mode=0o600)
            with patch.dict(os.environ, {"CANVAS_WRITE_POLICY": str(path)}):
                p = server.disabled_policy()
                legacy = {k: v for k, v in p.items() if k not in {x.POLICY_KEY, "approved_student_deactivation_grants", "approved_student_record_restore_grants"}}
                path.write_text(json.dumps(legacy | {"version": 13}))
                self.assertEqual(server.write_policy()[x.POLICY_KEY], [])
                for invalid in ("*", ["*"], ["a"*64]*2):
                    path.write_text(json.dumps(p | {x.POLICY_KEY: invalid}))
                    with self.assertRaises(server.ConfigurationError):
                        server.write_policy()
                path.write_text(json.dumps(p | {x.POLICY_KEY: ["a"*64]}))
                self.assertEqual(server.write_policy()[x.POLICY_KEY], ["a"*64])

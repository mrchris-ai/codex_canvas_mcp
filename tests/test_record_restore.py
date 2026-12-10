import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from canvas_mcp import server  # noqa: F401  (load server before its plug-in modules)
from canvas_mcp import record_restore


GRANTS = "approved_student_record_restore_grants"
C, U, A, Q = 30, 50, 70, 90


class RestoreFixture:
    """Shared fake Canvas; holds no tests."""

    def setUp(self):
        self.policy = {**server.disabled_policy(), "enabled": True}
        self.submission = {"user_id": U, "workflow_state": "unsubmitted", "score": None, "submitted_at": None,
                           "attempt": None, "submission_type": None, "late": False, "missing": True,
                           "late_policy_status": None, "submission_comments": [], "attachments": []}
        self.assignment = {"id": A, "course_id": C, "published": True, "name": "Quiz 1",
                           "quiz_id": Q, "submission_types": ["online_quiz"]}
        self.quiz = {"id": Q, "title": "Quiz 1", "access_code": None, "ip_filter": None,
                     "require_lockdown_browser": False}
        self.questions = [
            {"id": 1, "question_type": "multiple_choice_question", "points_possible": 1,
             "answers": [{"id": 11, "weight": 100}, {"id": 12, "weight": 0}]},
            {"id": 2, "question_type": "multiple_choice_question", "points_possible": 1,
             "answers": [{"id": 21, "weight": 0}, {"id": 22, "weight": 100}]},
        ]
        self.overrides = []
        self.writes = []
        mock.patch.object(server, "api_get", side_effect=self.fake_read).start()
        mock.patch.object(server, "provisioning_list", side_effect=self.fake_list).start()
        mock.patch.object(server, "request_api", side_effect=self.fake_write).start()
        mock.patch.object(server, "canvas_base_url", return_value="https://canvas.example.edu").start()
        mock.patch.object(server, "canvas_token", side_effect=AssertionError("No live credentials")).start()
        mock.patch.object(server, "write_policy", side_effect=lambda: self.policy).start()
        self.graphql_calls = []
        mock.patch.object(server, "request_graphql", side_effect=self.fake_graphql).start()
        mock.patch.object(record_restore, "_sleep", lambda s: None).start()
        self.addCleanup(mock.patch.stopall)

    def fake_graphql(self, query, variables):
        self.graphql_calls.append((query, copy.deepcopy(variables)))
        if getattr(self, "post_never_lands", False):
            return {"postAssignmentGrades": {"progress": {"_id": "9"}, "errors": None}}
        self.submission["posted_at"] = "2026-12-09T00:00:00Z"
        return {"postAssignmentGrades": {"progress": {"_id": "9"}, "errors": None}}

    # fake Canvas -------------------------------------------------------------
    def fake_read(self, path, query=None):
        if path == f"/api/v1/courses/{C}":
            return {"id": C, "name": "Course"}
        if path == f"/api/v1/courses/{C}/assignments/{A}":
            return copy.deepcopy(self.assignment)
        if path == f"/api/v1/courses/{C}/assignments/{A}/submissions/{U}":
            return copy.deepcopy(self.submission)
        if path == f"/api/v1/courses/{C}/quizzes/{Q}":
            return copy.deepcopy(self.quiz)
        if path == f"/api/v1/users/{U}/files":
            return copy.deepcopy(getattr(self, "user_files", []))
        if path == "/api/v1/users/self":
            return {"id": 8}
        if path == f"/api/v1/courses/{C}/students/submissions":
            return [copy.deepcopy(self.submission)] + copy.deepcopy(getattr(self, "other_submissions", []))
        raise AssertionError(path)

    def fake_list(self, path, query):
        if path.endswith("/enrollments"):
            return [{"id": 5, "user_id": U, "type": "StudentEnrollment", "enrollment_state": "active",
                     "user": {"name": "Student"}}]
        if path.endswith("/questions"):
            return copy.deepcopy(self.questions)
        if path.endswith("/overrides"):
            return copy.deepcopy(self.overrides)
        raise AssertionError(path)

    def fake_write(self, method, path, query=None, data=None):
        self.writes.append((method, path, query, copy.deepcopy(data)))
        if method == "POST" and path.endswith("/overrides"):
            self.overrides.append({"id": 400, "student_ids": [U]})
            return {"id": 400}
        if method == "DELETE" and path.endswith("/overrides/400"):
            self.overrides = []
            return {"id": 400}
        if path == f"/api/v1/courses/{C}/quizzes/{Q}/submissions":
            return {"quiz_submissions": [{"id": 600, "user_id": U, "attempt": 1, "validation_token": "tok"}]}
        if path == "/api/v1/quiz_submissions/600/questions":
            return {"quiz_submission_questions": []}
        if path.endswith("/submissions/600/complete"):
            self.submission.update(submission_type="online_quiz", score=1.0, attempt=1,
                                   submitted_at="2026-12-09T00:00:00Z", workflow_state="graded")
            return {"quiz_submissions": [{"id": 600}]}
        if method == "POST" and path == f"/api/v1/courses/{C}/assignments/{A}/submissions/{U}/files":
            return {"upload_url": "https://storage.example.com/up", "upload_params": {"k": "v"}}
        if method == "POST" and path == f"/api/v1/courses/{C}/assignments/{A}/submissions":
            if getattr(self, "submit_error", None):
                raise self.submit_error
            fid = data["submission"]["file_ids"][0]
            self.submission.update(submission_type="online_upload", attempt=1,
                                   submitted_at="2026-12-09T00:00:00Z", attachments=[{"id": fid, "size": 13}])
            return {}
        if method == "PUT" and "/comments/" in path:
            cid = int(path.rsplit("/", 1)[1])
            for c in self.submission["submission_comments"]:
                if c.get("id") == cid:
                    c["comment"] = data["comment"]
            return {}
        if method == "DELETE" and path.startswith("/api/v1/files/"):
            fid = int(path.rsplit("/", 1)[1])
            self.user_files = [f for f in getattr(self, "user_files", []) if f["id"] != fid]
            return {"id": fid}
        if method == "PUT":
            sub = data["submission"]
            if "posted_grade" in sub:
                self.submission["score"] = float(sub["posted_grade"])
            self.submission["late_policy_status"] = sub["late_policy_status"]
            if "comment" in data:
                self.submission["submission_comments"].append({"comment": data["comment"]["text_comment"]})
            return {}
        raise AssertionError((method, path))

    # helpers ------------------------------------------------------------------
    def quiz_args(self, **extra):
        return {"operation": "quiz_attempt", "course_id": C, "canvas_user_id": U, "assignment_id": A,
                "quiz_id": Q, "answers": [{"question_id": 1, "answer_id": 11}, {"question_id": 2, "answer_id": 21}],
                "expected_score": 1, **extra}

    def grade_args(self, **extra):
        return {"operation": "grade", "course_id": C, "canvas_user_id": U, "assignment_id": A,
                "score": 69, "comment": "Restored.", **extra}

    def approve(self, args):
        preview = record_restore.preview(args)
        self.policy[GRANTS] = [preview["approval_fingerprint"]]
        return {**args, "confirmation": preview["confirmation"]}


class RecordRestoreTests(RestoreFixture, unittest.TestCase):
    def test_preview_is_read_only(self):
        result = record_restore.preview(self.quiz_args())
        self.assertTrue(result["read_only"])
        self.assertEqual(result["replay_score"], 1.0)
        self.assertEqual(self.writes, [])

    def test_quiz_replay_acts_as_student_and_always_removes_override(self):
        result = record_restore.restore_quiz_attempt(self.approve(self.quiz_args()))
        self.assertTrue(result["verified"])
        methods = [(w[0], w[1]) for w in self.writes]
        self.assertEqual(methods[0], ("POST", f"/api/v1/courses/{C}/assignments/{A}/overrides"))
        self.assertEqual(methods[-1], ("DELETE", f"/api/v1/courses/{C}/assignments/{A}/overrides/400"))
        for method, path, query, _ in self.writes[1:-1]:
            self.assertEqual(query, {"as_user_id": str(U)})
        answered = self.writes[2][3]["quiz_questions"]
        self.assertEqual(answered, [{"id": 1, "answer": 11}, {"id": 2, "answer": 21}])
        self.assertEqual(self.writes[0][3]["assignment_override"]["student_ids"], [U])

    def test_override_removed_even_when_replay_fails(self):
        original = self.fake_write

        def failing(method, path, query=None, data=None):
            if path.endswith("/questions"):
                self.writes.append((method, path, query, data))
                raise RuntimeError("boom")
            return original(method, path, query=query, data=data)
        server.request_api.side_effect = failing
        with self.assertRaises(RuntimeError) as ctx:
            record_restore.restore_quiz_attempt(self.approve(self.quiz_args()))
        self.assertIn("Do not automatically retry", str(ctx.exception))
        self.assertEqual(self.writes[-1][0], "DELETE")
        self.assertEqual(self.overrides, [])

    def test_wrong_expected_score_or_foreign_answer_fails_before_writes(self):
        with self.assertRaises(ValueError):
            record_restore.preview(self.quiz_args(expected_score=2))
        args = self.quiz_args()
        args["answers"][0]["answer_id"] = 21
        with self.assertRaises(ValueError):
            record_restore.preview(args)
        self.assertEqual(self.writes, [])

    def test_answers_must_cover_exactly_the_quiz(self):
        args = self.quiz_args()
        args["answers"] = args["answers"][:1]
        with self.assertRaises(ValueError):
            record_restore.preview({**args, "expected_score": 1})

    def test_existing_submission_is_never_overwritten(self):
        self.submission.update(submitted_at="2026-01-01T00:00:00Z", attempt=1, submission_type="online_quiz",
                               score=0.0)
        with self.assertRaises(ValueError):
            record_restore.preview(self.quiz_args())

    def test_existing_student_override_blocks_replay(self):
        self.overrides = [{"id": 9, "student_ids": [U]}]
        with self.assertRaises(ValueError):
            record_restore.preview(self.quiz_args())

    def test_grant_and_confirmation_required_before_network_write(self):
        args = self.quiz_args()
        preview = record_restore.preview(args)
        with self.assertRaises(PermissionError):
            record_restore.restore_quiz_attempt({**args, "confirmation": preview["confirmation"]})
        self.policy[GRANTS] = [preview["approval_fingerprint"]]
        with self.assertRaises(PermissionError):
            record_restore.restore_quiz_attempt({**args, "confirmation": "wrong"})
        self.policy["enabled"] = False
        with self.assertRaises(PermissionError):
            record_restore.restore_quiz_attempt({**args, "confirmation": preview["confirmation"]})
        self.assertEqual(self.writes, [])

    def test_fingerprint_binds_origin_and_every_field(self):
        base = record_restore.fingerprint(record_restore.target(self.grade_args()))
        self.assertNotEqual(base, record_restore.fingerprint(record_restore.target(self.grade_args(score=70))))
        self.assertNotEqual(base, record_restore.fingerprint(record_restore.target(self.grade_args(comment="x"))))
        server.canvas_base_url.return_value = "https://other.example.edu"
        self.assertNotEqual(base, record_restore.fingerprint(record_restore.target(self.grade_args())))

    def test_grade_sets_score_late_status_and_comment_once(self):
        self.assignment.update(submission_types=["on_paper"], quiz_id=None)
        result = record_restore.restore_submission_grade(self.approve(self.grade_args()))
        self.assertTrue(result["verified"])
        put = [w for w in self.writes if w[0] == "PUT"][0][3]
        self.assertEqual(put["submission"], {"late_policy_status": "none", "posted_grade": "69"})
        again = record_restore.restore_submission_grade(self.approve(self.grade_args()))
        self.assertFalse(again["changed"])

    def test_grade_does_not_overwrite_different_score(self):
        self.submission["score"] = 50.0
        with self.assertRaises(ValueError):
            record_restore.preview(self.grade_args())

    def test_grade_equal_score_only_sets_status(self):
        self.submission["score"] = 69.0
        record_restore.restore_submission_grade(self.approve(self.grade_args(comment="")))
        put = [w for w in self.writes if w[0] == "PUT"][0][3]
        self.assertEqual(put, {"submission": {"late_policy_status": "none"}})

    def test_manual_post_assignment_posts_only_this_student(self):
        self.assignment.update(submission_types=["on_paper"], quiz_id=None, post_manually=True)
        result = record_restore.restore_submission_grade(self.approve(self.grade_args()))
        self.assertTrue(result["posted_for_student"])
        self.assertEqual(len(self.graphql_calls), 1)
        query, variables = self.graphql_calls[0]
        self.assertIn("onlyStudentIds", query)
        self.assertEqual(variables, {"assignmentId": str(A), "studentIds": [str(U)]})

    def test_graded_but_unposted_only_posts_without_rewriting_grade(self):
        self.assignment.update(submission_types=["on_paper"], quiz_id=None, post_manually=True)
        args = self.grade_args()
        self.submission.update(score=69.0, late_policy_status="none", posted_at=None,
                               submission_comments=[{"comment": args["comment"]}])
        self.assertTrue(record_restore.preview(args)["needs_post"])
        result = record_restore.restore_submission_grade(self.approve(args))
        self.assertTrue(result["changed"])
        self.assertEqual([w for w in self.writes if w[0] == "PUT"], [])
        self.assertEqual(len(self.graphql_calls), 1)
        self.assertFalse(record_restore.restore_submission_grade(self.approve(args))["changed"])

    def test_automatic_post_assignment_is_not_posted_by_tool(self):
        self.assignment.update(submission_types=["on_paper"], quiz_id=None, post_manually=False)
        record_restore.restore_submission_grade(self.approve(self.grade_args()))
        self.assertEqual(self.graphql_calls, [])

    def test_post_that_never_lands_is_uncertain(self):
        self.assignment.update(submission_types=["on_paper"], quiz_id=None, post_manually=True)
        self.post_never_lands = True
        with self.assertRaisesRegex(RuntimeError, "Do not automatically retry"):
            record_restore.restore_submission_grade(self.approve(self.grade_args()))

    def test_unverifiable_override_teardown_is_uncertain(self):
        real = server.provisioning_list.side_effect
        def flaky(path, query):
            if path.endswith("/overrides") and any(w[0] == "DELETE" for w in self.writes):
                raise RuntimeError("network")
            return real(path, query)
        server.provisioning_list.side_effect = flaky
        with self.assertRaisesRegex(RuntimeError, "may still be open"):
            record_restore.restore_quiz_attempt(self.approve(self.quiz_args()))

    def test_read_back_failure_after_write_is_uncertain(self):
        real = server.api_get.side_effect
        def failing(path, query=None):
            if path.endswith(f"/submissions/{U}") and any(w[0] == "DELETE" for w in self.writes):
                raise RuntimeError("timeout")
            return real(path, query)
        server.api_get.side_effect = failing
        with self.assertRaisesRegex(RuntimeError, "Do not automatically retry"):
            record_restore.restore_quiz_attempt(self.approve(self.quiz_args()))

    def test_unknown_or_missing_fields_rejected(self):
        with self.assertRaises(ValueError):
            record_restore.target({**self.grade_args(), "extra": 1})
        with self.assertRaises(ValueError):
            record_restore.target({**self.grade_args(), "operation": "delete"})
        args = self.grade_args()
        del args["comment"]
        with self.assertRaises(ValueError):
            record_restore.target(args)

    def test_file_must_be_pdf_inside_root_and_match_hash(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as other:
            data = b"%PDF-1.4 test"
            inside = Path(root, "work.pdf"); inside.write_bytes(data)
            outside = Path(other, "work.pdf"); outside.write_bytes(data)
            digest = hashlib.sha256(data).hexdigest()
            with mock.patch.dict(os.environ, {"CANVAS_RECORD_RESTORE_ROOT": root}):
                ok = {"operation": "file_submission", "course_id": C, "canvas_user_id": U,
                      "assignment_id": A, "file_path": str(inside), "sha256": digest, "size": len(data)}
                record_restore.read_restore_file(record_restore.target(ok))
                with self.assertRaises(PermissionError):
                    record_restore.read_restore_file(record_restore.target({**ok, "file_path": str(outside)}))
                with self.assertRaises(ValueError):
                    record_restore.read_restore_file(record_restore.target({**ok, "sha256": "0" * 64}))
                txt = Path(root, "work.txt"); txt.write_bytes(data)
                with self.assertRaises(ValueError):
                    record_restore.read_restore_file(record_restore.target({**ok, "file_path": str(txt)}))

    def test_tool_contract_marks_writes_destructive(self):
        tools = {t["name"]: t for t in record_restore.tools()}
        self.assertTrue(tools["canvas_preview_student_record_restore"]["annotations"]["readOnlyHint"])
        for name in ("canvas_restore_quiz_attempt", "canvas_restore_file_submission",
                     "canvas_restore_submission_grade", "canvas_restore_comment_rewrite",
                     "canvas_restore_duplicate_upload_delete"):
            self.assertFalse(tools[name]["annotations"]["readOnlyHint"])
            self.assertTrue(tools[name]["annotations"]["destructiveHint"])
            self.assertIn(name, [t["name"] for t in server.TOOLS])


class RecordRestoreFileTests(RestoreFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.assignment.update(submission_types=["online_upload"], quiz_id=None)
        self.root = tempfile.TemporaryDirectory(); self.addCleanup(self.root.cleanup)
        self.data = b"%PDF-1.4 test"
        self.path = Path(self.root.name, "work.pdf"); self.path.write_bytes(self.data)
        mock.patch.dict(os.environ, {"CANVAS_RECORD_RESTORE_ROOT": self.root.name}).start()
        self.storage = mock.patch.object(server, "post_image_payload", return_value=(201, "/api/v1/files/77")).start()
        mock.patch.object(server, "request_canvas_location", return_value={"id": 77, "size": len(self.data)}).start()

    def file_args(self):
        return {"operation": "file_submission", "course_id": C, "canvas_user_id": U, "assignment_id": A,
                "file_path": str(self.path), "sha256": hashlib.sha256(self.data).hexdigest(),
                "size": len(self.data)}

    def test_submit_happens_inside_temporary_student_window(self):
        result = record_restore.restore_file_submission(self.approve(self.file_args()))
        self.assertTrue(result["verified"])
        self.assertEqual(result["file_id"], 77)
        calls = [(w[0], w[1]) for w in self.writes]
        submit = calls.index(("POST", f"/api/v1/courses/{C}/assignments/{A}/submissions"))
        self.assertEqual(calls[submit - 1], ("POST", f"/api/v1/courses/{C}/assignments/{A}/overrides"))
        self.assertEqual(calls[submit + 1], ("DELETE", f"/api/v1/courses/{C}/assignments/{A}/overrides/400"))
        self.assertEqual(self.overrides, [])

    def test_student_folder_file_is_never_reused(self):
        self.user_files = [{"id": 55, "display_name": "work.pdf", "size": len(self.data),
                            "upload_status": "success", "content-type": "application/pdf"}]
        result = record_restore.restore_file_submission(self.approve(self.file_args()))
        self.assertEqual(result["file_id"], 77)
        self.storage.assert_called_once()

    def test_window_closed_when_submit_is_refused(self):
        self.submit_error = RuntimeError("403")
        with self.assertRaises(RuntimeError):
            record_restore.restore_file_submission(self.approve(self.file_args()))
        self.assertEqual(self.writes[-1][0], "DELETE")
        self.assertEqual(self.overrides, [])


class RecordRestoreCleanupTests(RestoreFixture, unittest.TestCase):
    OLD, NEW = "Restored. Original comment: x", "INSTRUCTOR FEEDBACK: x\n\n\nRestored."

    def setUp(self):
        super().setUp()
        self.assignment.update(submission_types=["online_upload"], quiz_id=None)
        self.submission.update(submission_type="online_upload", attempt=1, submitted_at="2026-12-09T00:00:00Z",
                               attachments=[{"id": 77, "size": 13}],
                               submission_comments=[{"id": 5, "author_id": 8, "comment": self.OLD},
                                                    {"id": 6, "author_id": 99, "comment": "teacher"}])
        self.user_files = [{"id": 55, "display_name": "work.pdf", "size": 13},
                           {"id": 77, "display_name": "work-1.pdf", "size": 13}]

    def rewrite_args(self, **extra):
        return {"operation": "comment_rewrite", "course_id": C, "canvas_user_id": U, "assignment_id": A,
                "comment_id": 5, "old_comment": self.OLD, "new_comment": self.NEW, **extra}

    def dup_args(self, **extra):
        return {"operation": "duplicate_upload_delete", "course_id": C, "canvas_user_id": U, "assignment_id": A,
                "file_id": 55, "file_name": "work.pdf", "size": 13, **extra}

    def test_rewrite_replaces_own_comment_once(self):
        result = record_restore.rewrite_comment(self.approve(self.rewrite_args()))
        self.assertTrue(result["verified"])
        self.assertEqual(self.submission["submission_comments"][0]["comment"], self.NEW)
        self.assertFalse(record_restore.rewrite_comment(self.approve(self.rewrite_args()))["changed"])

    def test_rewrite_refuses_other_authors_comment(self):
        with self.assertRaisesRegex(ValueError, "this API user"):
            record_restore.preview(self.rewrite_args(comment_id=6, old_comment="teacher"))

    def test_rewrite_refuses_changed_text(self):
        self.submission["submission_comments"][0]["comment"] = "edited by someone"
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            record_restore.preview(self.rewrite_args())

    def test_duplicate_upload_deleted_and_submitted_copy_kept(self):
        result = record_restore.delete_duplicate_upload(self.approve(self.dup_args()))
        self.assertEqual(result["deleted_file_id"], 55)
        self.assertEqual([f["id"] for f in self.user_files], [77])
        self.assertEqual([w[1] for w in self.writes], ["/api/v1/files/55"])

    def test_submitted_copy_is_never_deleted(self):
        with self.assertRaisesRegex(ValueError, "submitted copy"):
            record_restore.preview(self.dup_args(file_id=77, file_name="work-1.pdf"))

    def test_file_attached_elsewhere_is_never_deleted(self):
        self.other_submissions = [{"attachments": [{"id": 55}]}]
        with self.assertRaisesRegex(ValueError, "attached"):
            record_restore.preview(self.dup_args())

    def test_no_kept_copy_means_not_a_duplicate(self):
        self.submission["attachments"] = []
        with self.assertRaisesRegex(ValueError, "not a duplicate"):
            record_restore.preview(self.dup_args())


class RecordRestorePolicyTests(unittest.TestCase):
    def test_version_16_requires_unique_fingerprints_and_v15_still_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "policy.json")
            with mock.patch.dict(os.environ, {"CANVAS_WRITE_POLICY": str(path)}):
                v15 = {k: v for k, v in server.disabled_policy().items() if k != GRANTS}
                v15["version"] = 15
                path.write_text(json.dumps(v15)); os.chmod(path, 0o600)
                self.assertEqual(server.write_policy()[GRANTS], [])
                v16 = {**server.disabled_policy(), GRANTS: ["a" * 64, "a" * 64]}
                path.write_text(json.dumps(v16))
                with self.assertRaises(server.ConfigurationError):
                    server.write_policy()
                v16[GRANTS] = ["not-a-hash"]
                path.write_text(json.dumps(v16))
                with self.assertRaises(server.ConfigurationError):
                    server.write_policy()
                v16[GRANTS] = ["b" * 64]
                path.write_text(json.dumps(v16))
                self.assertEqual(server.write_policy()[GRANTS], ["b" * 64])


if __name__ == "__main__":
    unittest.main()

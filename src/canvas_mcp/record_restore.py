"""Exact restoration of one student's lost assignment records from a trusted backup.

Three narrow operations, each bound to one course, one student and one assignment:

* ``quiz_attempt``: replay a Classic Quiz attempt as the student with the exact answers
  from the backup. The quiz is opened for that student alone through a temporary
  assignment override, which is always removed afterward.
* ``file_submission``: submit one backed-up PDF for the student (Submit for Student).
* ``grade``: set one score, mark the late status ``none`` and add one comment.

Every operation requires an enabled private policy (version 16) containing the exact
origin-bound fingerprint in ``approved_student_record_restore_grants``, the preview
confirmation, and MCP-client approval. Nothing is overwritten: a quiz or file is only
restored when the student has no submission, and a grade is only set when the current
score is empty or already equal to the target.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from canvas_mcp import server as api


OPERATIONS = ("quiz_attempt", "file_submission", "grade", "comment_rewrite", "duplicate_upload_delete")
POLICY_KEY = "approved_student_record_restore_grants"
ROOT_SETTING = "CANVAS_RECORD_RESTORE_ROOT"
MAX_RESTORE_FILE_BYTES = 50 * 1024 * 1024
MAX_COMMENT_CHARS = 4000
MAX_QUIZ_QUESTIONS = 200
QUIZ_WINDOW_MINUTES = 10
POST_POLL_SECONDS = (1, 2, 3, 5, 8, 13)
_sleep = time.sleep
POST_GRADES_MUTATION = (
    "mutation($assignmentId: ID!, $studentIds: [ID!]) {"
    " postAssignmentGrades(input: {assignmentId: $assignmentId, onlyStudentIds: $studentIds})"
    " { progress { _id } errors { attribute message } } }")
OVERRIDE_TITLE = "Record restore (temporary)"
SUPPORTED_QUESTION_TYPES = {"multiple_choice_question", "true_false_question"}
BASE_FIELDS = {"operation", "course_id", "canvas_user_id", "assignment_id"}
OPERATION_FIELDS = {
    "quiz_attempt": {"quiz_id", "answers", "expected_score"},
    "file_submission": {"file_path", "sha256", "size"},
    "grade": {"score", "comment"},
    "comment_rewrite": {"comment_id", "old_comment", "new_comment"},
    "duplicate_upload_delete": {"file_id", "file_name", "size"},
}
GUIDANCE = (
    "Restore one identified student's lost record for one exact assignment from a trusted "
    "backup (for example a Canvas test-instance copy). Preview is read-only and returns the "
    "approval fingerprint and confirmation. The write requires enabled private policy version 16 "
    "with that exact fingerprint in approved_student_record_restore_grants, the preview "
    "confirmation, and MCP-client approval. The human's explicit restore request for the identified "
    "student, course and assignments authorizes the temporary exact grants; preserve unrelated "
    "permissions and mode 0600 and remove request-added grants after verification. "
    "quiz_attempt acts as the student (Canvas as_user_id; needs the become-user permission) to "
    "submit exactly the backed-up multiple-choice answers, opening the quiz for that student only "
    "through a temporary override that is always deleted, and verifies the automatic score. "
    "file_submission submits one PDF under CANVAS_RECORD_RESTORE_ROOT for the student. "
    "grade sets one score, late status none and one comment. comment_rewrite replaces the exact "
    "text of one comment this API user wrote on the restored submission (for readability; it never "
    "edits other people's comments). duplicate_upload_delete removes one restore upload left in the "
    "student's files that is not attached to any of the student's submissions, only when the "
    "assignment's submission already holds a same-size copy. Existing submissions and different "
    "existing scores are never overwritten. Never automatically retry an uncertain write; inspect "
    "the submission through read-only tools first."
)


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("sha256 must be 64 lowercase hexadecimal characters.")
    return value


def _comment_text(value: Any, key: str, allow_empty: bool) -> str:
    if not isinstance(value, str) or len(value) > MAX_COMMENT_CHARS or (not allow_empty and not value.strip()):
        raise ValueError(f"{key} must be a string of at most 4000 characters"
                         + ("." if allow_empty else " and not blank."))
    if any(ord(c) < 32 and c not in "\n\t" for c in value):
        raise ValueError(f"{key} cannot contain control characters.")
    return value


def target(args: Any, apply: bool = False) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ValueError("Record restore requires an object.")
    operation = args.get("operation")
    if operation not in OPERATIONS:
        raise ValueError("operation must be one of: " + ", ".join(OPERATIONS) + ".")
    expected = BASE_FIELDS | OPERATION_FIELDS[operation] | ({"confirmation"} if apply else set())
    if set(args) != expected:
        raise ValueError("Record restore requires only the exact documented fields for this operation.")
    result: dict[str, Any] = {"operation": operation}
    for key in ("course_id", "canvas_user_id", "assignment_id"):
        result[key] = api.require_positive_id(args[key], key)
    if operation == "quiz_attempt":
        result["quiz_id"] = api.require_positive_id(args["quiz_id"], "quiz_id")
        answers = args["answers"]
        if not isinstance(answers, list) or not 0 < len(answers) <= MAX_QUIZ_QUESTIONS:
            raise ValueError("answers must list 1 to 200 question answers.")
        normalized = []
        for item in answers:
            if not isinstance(item, dict) or set(item) != {"question_id", "answer_id"}:
                raise ValueError("Each answer must contain only question_id and answer_id.")
            normalized.append({"question_id": api.require_positive_id(item["question_id"], "question_id"),
                               "answer_id": api.require_positive_id(item["answer_id"], "answer_id")})
        if len({a["question_id"] for a in normalized}) != len(normalized):
            raise ValueError("answers must not repeat a question.")
        result["answers"] = sorted(normalized, key=lambda a: a["question_id"])
        result["expected_score"] = api.require_number(args["expected_score"], "expected_score")
    elif operation == "file_submission":
        path = api.require_text(args["file_path"], "file_path", 1024)
        if not path.startswith("/"):
            raise ValueError("file_path must be absolute.")
        result["file_path"] = path
        result["sha256"] = _sha256_text(args["sha256"])
        size = args["size"]
        if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_RESTORE_FILE_BYTES:
            raise ValueError("size must be a positive integer no larger than 50 MiB.")
        result["size"] = size
    elif operation == "grade":
        result["score"] = api.require_number(args["score"], "score")
        result["comment"] = _comment_text(args["comment"], "comment", allow_empty=True)
    elif operation == "comment_rewrite":
        result["comment_id"] = api.require_positive_id(args["comment_id"], "comment_id")
        result["old_comment"] = _comment_text(args["old_comment"], "old_comment", allow_empty=False)
        result["new_comment"] = _comment_text(args["new_comment"], "new_comment", allow_empty=False)
        if result["old_comment"] == result["new_comment"]:
            raise ValueError("new_comment must differ from old_comment.")
    else:
        result["file_id"] = api.require_positive_id(args["file_id"], "file_id")
        result["file_name"] = api.require_text(args["file_name"], "file_name", 255)
        size = args["size"]
        if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_RESTORE_FILE_BYTES:
            raise ValueError("size must be a positive integer no larger than 50 MiB.")
        result["size"] = size
    return result


def fingerprint(t: dict[str, Any]) -> str:
    payload = {"origin": api.canvas_base_url(), "operation": "restore_student_record", "target": t}
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def confirmation(t: dict[str, Any]) -> str:
    return "APPROVE CANVAS STUDENT RECORD RESTORE " + fingerprint(t)


def require_approval(t: dict[str, Any], supplied: Any) -> None:
    policy = api.write_policy()
    if not policy["enabled"] or fingerprint(t) not in policy.get(POLICY_KEY, []):
        raise PermissionError("This exact student record restore lacks local policy approval.")
    if supplied != confirmation(t):
        raise PermissionError("Record restore confirmation must exactly match the preview.")


# ---------------------------------------------------------------- reads

def _submission(t: dict[str, Any]) -> dict[str, Any]:
    record = api.api_get(
        f"/api/v1/courses/{t['course_id']}/assignments/{t['assignment_id']}/submissions/{t['canvas_user_id']}",
        {"include[]": ["submission_comments"]})
    if not isinstance(record, dict) or record.get("user_id") != t["canvas_user_id"]:
        raise ValueError("Canvas returned no submission record for this student and assignment.")
    return record


def _common(t: dict[str, Any]) -> dict[str, Any]:
    course = api.api_get(f"/api/v1/courses/{t['course_id']}")
    if not isinstance(course, dict) or course.get("id") != t["course_id"]:
        raise ValueError("The exact course was not found.")
    enrollments = api.provisioning_list(f"/api/v1/courses/{t['course_id']}/enrollments",
                                        {"user_id": t["canvas_user_id"], "state[]": ["active"]})
    students = [e for e in enrollments if e.get("type") == "StudentEnrollment"
                and e.get("user_id") == t["canvas_user_id"] and e.get("enrollment_state") == "active"]
    if not students:
        raise ValueError("The student has no active student enrollment in this course.")
    assignment = api.api_get(f"/api/v1/courses/{t['course_id']}/assignments/{t['assignment_id']}")
    if (not isinstance(assignment, dict) or assignment.get("id") != t["assignment_id"]
            or assignment.get("course_id") != t["course_id"] or not assignment.get("published")):
        raise ValueError("The exact published assignment was not found in this course.")
    return {"course_name": course.get("name"), "student_name": (students[0].get("user") or {}).get("name"),
            "assignment": assignment, "submission": _submission(t)}


def _student_overrides(t: dict[str, Any]) -> list[dict[str, Any]]:
    overrides = api.provisioning_list(
        f"/api/v1/courses/{t['course_id']}/assignments/{t['assignment_id']}/overrides", {})
    return [o for o in overrides if t["canvas_user_id"] in (o.get("student_ids") or [])]


def _quiz_context(t: dict[str, Any], common: dict[str, Any]) -> dict[str, Any]:
    assignment = common["assignment"]
    if assignment.get("quiz_id") != t["quiz_id"] or assignment.get("submission_types") != ["online_quiz"]:
        raise ValueError("The assignment is not the exact Classic Quiz named in the request.")
    quiz = api.api_get(f"/api/v1/courses/{t['course_id']}/quizzes/{t['quiz_id']}")
    if not isinstance(quiz, dict) or quiz.get("id") != t["quiz_id"]:
        raise ValueError("The exact quiz was not found.")
    if quiz.get("access_code") or quiz.get("ip_filter") or quiz.get("require_lockdown_browser"):
        raise ValueError("Quizzes with an access code, IP filter or lockdown browser are not supported.")
    questions = api.provisioning_list(f"/api/v1/courses/{t['course_id']}/quizzes/{t['quiz_id']}/questions", {})
    by_id = {q.get("id"): q for q in questions}
    if set(by_id) != {a["question_id"] for a in t["answers"]}:
        raise ValueError("The answers must cover exactly the quiz's current questions.")
    score = 0.0
    for answer in t["answers"]:
        question = by_id[answer["question_id"]]
        if question.get("question_type") not in SUPPORTED_QUESTION_TYPES:
            raise ValueError("Only multiple-choice and true/false questions can be replayed.")
        choice = next((c for c in question.get("answers") or [] if c.get("id") == answer["answer_id"]), None)
        if choice is None:
            raise ValueError(f"Answer {answer['answer_id']} does not belong to question {answer['question_id']}.")
        if choice.get("weight") == 100:
            score += float(question.get("points_possible") or 0)
    if abs(score - t["expected_score"]) > 1e-6:
        raise ValueError(f"Replaying these answers would score {score}, not the expected {t['expected_score']}.")
    return {"quiz_title": quiz.get("title"), "replay_score": score, "student_overrides": _student_overrides(t)}


def restore_root() -> Path:
    configured = api.upload_root_setting(ROOT_SETTING)
    path = Path(configured).expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise api.ConfigurationError(f"{ROOT_SETTING} must be an absolute, non-symlink directory.")
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise api.ConfigurationError(f"{ROOT_SETTING} is unavailable.") from exc
    if not resolved.is_dir() or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
        raise api.ConfigurationError(f"{ROOT_SETTING} must be a directory owned by the current user.")
    return resolved


def read_restore_file(t: dict[str, Any]) -> tuple[Path, bytes]:
    root = restore_root()
    path = Path(t["file_path"])
    if path.is_symlink():
        raise PermissionError("The restore file must not be a symbolic link.")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("The restore file is unavailable.") from exc
    if root not in resolved.parents:
        raise PermissionError(f"The restore file must be inside {ROOT_SETTING}.")
    if resolved.suffix.lower() != ".pdf":
        raise ValueError("Only PDF files can be restored.")
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
        raise PermissionError("The restore file must be a regular file owned by the current user.")
    data = resolved.read_bytes()
    if len(data) != t["size"] or hashlib.sha256(data).hexdigest() != t["sha256"]:
        raise ValueError("The restore file does not match the approved size and SHA-256.")
    if not data.startswith(b"%PDF-"):
        raise ValueError("The restore file is not a PDF.")
    return resolved, data


def _is_unsubmitted(submission: dict[str, Any]) -> bool:
    return not submission.get("submitted_at") and not submission.get("attempt")


def _comment_context(t: dict[str, Any], submission: dict[str, Any]) -> dict[str, Any]:
    matches = [c for c in submission.get("submission_comments") or [] if c.get("id") == t["comment_id"]]
    if len(matches) != 1:
        raise ValueError("The comment is not on this student's submission for this assignment.")
    comment = matches[0]
    me = api.api_get("/api/v1/users/self", {})
    if not isinstance(me, dict) or comment.get("author_id") != me.get("id"):
        raise ValueError("Only a comment written by this API user can be rewritten.")
    text = comment.get("comment")
    if text == t["new_comment"]:
        return {"already_restored": True}
    if text != t["old_comment"]:
        raise ValueError("The comment text no longer matches old_comment; it will not be changed.")
    return {"already_restored": False}


def _student_files_named(t: dict[str, Any]) -> list[dict[str, Any]]:
    files = api.api_get(f"/api/v1/users/{t['canvas_user_id']}/files",
                        {"search_term": t["file_name"], "per_page": 100})
    return [f for f in files or [] if isinstance(f, dict)]


def _duplicate_upload_context(t: dict[str, Any], submission: dict[str, Any]) -> dict[str, Any]:
    present = [f for f in _student_files_named(t) if f.get("id") == t["file_id"]]
    if not present:
        return {"already_restored": True}
    f = present[0]
    if f.get("display_name") != t["file_name"] or f.get("size") != t["size"]:
        raise ValueError("The file's name or size does not match the request.")
    kept = [a for a in submission.get("attachments") or [] if a.get("size") == t["size"]]
    if submission.get("submission_type") != "online_upload" or not kept:
        raise ValueError("The submission does not hold a same-size copy; the upload is not a duplicate.")
    if any(a.get("id") == t["file_id"] for a in kept):
        raise ValueError("The file is the submitted copy itself; it will not be deleted.")
    every = api.api_get(f"/api/v1/courses/{t['course_id']}/students/submissions",
                        {"student_ids[]": [str(t["canvas_user_id"])], "per_page": 100})
    for s in every or []:
        if any(a.get("id") == t["file_id"] for a in s.get("attachments") or []):
            raise ValueError("The file is attached to one of the student's submissions; it will not be deleted.")
    return {"already_restored": False, "kept_submission_file_ids": [a.get("id") for a in kept]}


def preflight(t: dict[str, Any]) -> dict[str, Any]:
    common = _common(t)
    submission = common["submission"]
    result = {"course_name": common["course_name"], "student_name": common["student_name"],
              "assignment_name": common["assignment"].get("name"),
              "current": {"workflow_state": submission.get("workflow_state"), "score": submission.get("score"),
                          "submitted_at": submission.get("submitted_at"), "attempt": submission.get("attempt"),
                          "late": submission.get("late"), "missing": submission.get("missing"),
                          "late_policy_status": submission.get("late_policy_status"),
                          "posted_at": submission.get("posted_at")}}
    op = t["operation"]
    if op == "quiz_attempt":
        quiz = _quiz_context(t, common)
        result.update(quiz)
        result["already_restored"] = (submission.get("submission_type") == "online_quiz"
                                      and submission.get("score") == t["expected_score"])
        if not result["already_restored"]:
            if not _is_unsubmitted(submission):
                raise ValueError("The student already has a quiz submission; it will not be overwritten.")
            if quiz["student_overrides"]:
                raise ValueError("The student already has an assignment override; inspect it first.")
    elif op == "file_submission":
        if "online_upload" not in (common["assignment"].get("submission_types") or []):
            raise ValueError("The assignment does not accept file uploads.")
        read_restore_file(t)
        attachments = submission.get("attachments") or []
        result["already_restored"] = (submission.get("submission_type") == "online_upload"
                                      and any(a.get("size") == t["size"] for a in attachments))
        if not result["already_restored"]:
            if not _is_unsubmitted(submission):
                raise ValueError("The student already has a submission; it will not be overwritten.")
            if _student_overrides(t):
                raise ValueError("The student already has an assignment override; inspect it first.")
    elif op == "comment_rewrite":
        result.update(_comment_context(t, submission))
    elif op == "duplicate_upload_delete":
        result.update(_duplicate_upload_context(t, submission))
    else:
        current = submission.get("score")
        if current is not None and abs(float(current) - t["score"]) > 1e-6:
            raise ValueError(f"The current score {current} differs from {t['score']}; it will not be overwritten.")
        comments = [c.get("comment") for c in submission.get("submission_comments") or []]
        result["comment_present"] = (not t["comment"]) or t["comment"] in comments
        result["needs_post"] = bool(common["assignment"].get("post_manually")) and not submission.get("posted_at")
        result["already_restored"] = (current is not None and submission.get("late_policy_status") == "none"
                                      and result["comment_present"] and not result["needs_post"])
    return result


def preview(args: dict[str, Any]) -> dict[str, Any]:
    t = target(args)
    p = preflight(t)
    return {"target": t, **p, "approval_fingerprint": fingerprint(t), "confirmation": confirmation(t),
            "policy_key": POLICY_KEY, "read_only": True}


# ---------------------------------------------------------------- writes

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uncertain(t: dict[str, Any], exc: Exception, extra: str = "") -> RuntimeError:
    return RuntimeError(
        f"Record restore outcome needs inspection for course {t['course_id']}, assignment "
        f"{t['assignment_id']}, student {t['canvas_user_id']}: {exc}. {extra}"
        "Do not automatically retry; read the submission (and any overrides) first.")


def _open_for_student(t: dict[str, Any]) -> int:
    now = _now()
    window = {"unlock_at": api.format_iso8601_datetime(now - timedelta(minutes=1)),
              "due_at": api.format_iso8601_datetime(now + timedelta(minutes=QUIZ_WINDOW_MINUTES)),
              "lock_at": api.format_iso8601_datetime(now + timedelta(minutes=QUIZ_WINDOW_MINUTES))}
    override = api.request_api(
        "POST", f"/api/v1/courses/{t['course_id']}/assignments/{t['assignment_id']}/overrides",
        data={"assignment_override": {"student_ids": [t["canvas_user_id"]], "title": OVERRIDE_TITLE, **window}})
    if not isinstance(override, dict) or not isinstance(override.get("id"), int):
        raise _uncertain(t, RuntimeError("override creation returned no id"))
    return override["id"]


def _close_for_student(t: dict[str, Any], override_id: int, error: Exception | None) -> None:
    cleanup_error: Exception | None = None
    try:
        api.request_api("DELETE",
                        f"/api/v1/courses/{t['course_id']}/assignments/{t['assignment_id']}/overrides/{override_id}")
    except Exception as exc:
        cleanup_error = exc
    remaining: list[dict[str, Any]] = []
    if cleanup_error is None:
        try:
            remaining = [o for o in _student_overrides(t) if o.get("id") == override_id]
        except Exception as exc:  # unverified teardown is treated as a failed teardown
            cleanup_error = exc
    if cleanup_error or remaining:
        prior = f"The write itself also failed: {error}. " if error else ""
        raise _uncertain(t, cleanup_error or RuntimeError("temporary override still present"),
                         f"Temporary override {override_id} may still be open for the student; delete it. {prior}")
    if error:
        raise _uncertain(t, error, "The temporary override was removed. ")


def restore_quiz_attempt(args: dict[str, Any]) -> dict[str, Any]:
    t = target(args, apply=True)
    if t["operation"] != "quiz_attempt":
        raise ValueError("This tool restores only quiz_attempt operations.")
    require_approval(t, args["confirmation"])
    before = preflight(t)
    if before["already_restored"]:
        return {"target": t, "changed": False, "verified": True, "score": before["current"]["score"]}
    c, a, q, u = t["course_id"], t["assignment_id"], t["quiz_id"], t["canvas_user_id"]
    override_id = _open_for_student(t)
    as_student = {"as_user_id": str(u)}
    error: Exception | None = None
    try:
        started = api.request_api("POST", f"/api/v1/courses/{c}/quizzes/{q}/submissions", query=as_student, data={})
        qs = (started or {}).get("quiz_submissions") or []
        if len(qs) != 1 or qs[0].get("user_id") != u:
            raise RuntimeError("Canvas did not start exactly one quiz attempt for the student.")
        qs_id, attempt, token = qs[0]["id"], qs[0]["attempt"], qs[0]["validation_token"]
        api.request_api("POST", f"/api/v1/quiz_submissions/{qs_id}/questions", query=as_student,
                        data={"attempt": attempt, "validation_token": token,
                              "quiz_questions": [{"id": x["question_id"], "answer": x["answer_id"]}
                                                 for x in t["answers"]]})
        api.request_api("POST", f"/api/v1/courses/{c}/quizzes/{q}/submissions/{qs_id}/complete",
                        query=as_student, data={"attempt": attempt, "validation_token": token})
    except Exception as exc:  # cleanup below, then report without retrying
        error = exc
    _close_for_student(t, override_id, error)
    try:
        after = _submission(t)
        if after.get("submission_type") != "online_quiz" or after.get("score") != t["expected_score"]:
            raise RuntimeError(f"read-back score {after.get('score')} != {t['expected_score']}")
    except Exception as exc:
        raise _uncertain(t, exc) from exc
    return {"target": t, "changed": True, "verified": True, "score": after.get("score"),
            "submitted_at": after.get("submitted_at"), "temporary_override_removed": override_id}


def _upload_for_student(t: dict[str, Any], path: Path, data: bytes) -> int:
    c, a, u = t["course_id"], t["assignment_id"], t["canvas_user_id"]
    initial = api.request_api("POST", f"/api/v1/courses/{c}/assignments/{a}/submissions/{u}/files",
                              data={"name": path.name, "size": len(data), "content_type": "application/pdf",
                                    "on_duplicate": "rename"})
    if not isinstance(initial, dict):
        raise RuntimeError("Canvas returned an invalid submission upload response.")
    try:
        status, location = api.post_image_payload(initial.get("upload_url"), initial.get("upload_params"),
                                                   path, "application/pdf", file_data=data)
        if 300 <= status < 400:
            created = api.request_canvas_location("POST", location)
        elif status == 201:
            created = api.request_canvas_location("GET", location)
        else:
            raise RuntimeError(f"storage returned HTTP {status}")
        file_id = api.require_positive_id((created or {}).get("id"), "file id")
        if created.get("size") != len(data):
            raise RuntimeError("uploaded file size does not match")
    except Exception as exc:
        raise _uncertain(t, exc) from exc
    return file_id


def restore_file_submission(args: dict[str, Any]) -> dict[str, Any]:
    t = target(args, apply=True)
    if t["operation"] != "file_submission":
        raise ValueError("This tool restores only file_submission operations.")
    require_approval(t, args["confirmation"])
    before = preflight(t)
    if before["already_restored"]:
        return {"target": t, "changed": False, "verified": True}
    path, data = read_restore_file(t)
    c, a, u = t["course_id"], t["assignment_id"], t["canvas_user_id"]
    # Always upload the verified bytes; never reuse a file from the student's own folder,
    # which the student controls and could replace with different content.
    file_id = _upload_for_student(t, path, data)
    override_id = _open_for_student(t)
    error: Exception | None = None
    try:
        api.request_api("POST", f"/api/v1/courses/{c}/assignments/{a}/submissions",
                        data={"submission": {"submission_type": "online_upload", "file_ids": [file_id],
                                             "user_id": u}})
    except Exception as exc:
        error = exc
    _close_for_student(t, override_id, error)
    try:
        after = _submission(t)
        if (after.get("submission_type") != "online_upload"
                or not any(x.get("id") == file_id for x in after.get("attachments") or [])):
            raise RuntimeError("read-back did not show the uploaded file")
    except Exception as exc:
        raise _uncertain(t, exc) from exc
    return {"target": t, "changed": True, "verified": True, "file_id": file_id,
            "submitted_at": after.get("submitted_at"), "temporary_override_removed": override_id}


def restore_submission_grade(args: dict[str, Any]) -> dict[str, Any]:
    t = target(args, apply=True)
    if t["operation"] != "grade":
        raise ValueError("This tool restores only grade operations.")
    require_approval(t, args["confirmation"])
    before = preflight(t)
    if before["already_restored"]:
        return {"target": t, "changed": False, "verified": True}
    c, a, u = t["course_id"], t["assignment_id"], t["canvas_user_id"]
    graded = (before["current"]["score"] is not None and before["current"].get("late_policy_status") == "none"
              and before["comment_present"])
    try:
        if not graded:
            submission: dict[str, Any] = {"late_policy_status": "none"}
            if before["current"]["score"] is None:
                submission["posted_grade"] = format(t["score"], "g")
            data: dict[str, Any] = {"submission": submission}
            if t["comment"] and not before["comment_present"]:
                data["comment"] = {"text_comment": t["comment"]}
            api.request_api("PUT", f"/api/v1/courses/{c}/assignments/{a}/submissions/{u}", data=data)
        posted = False
        if before["needs_post"]:
            _post_for_student(t)
            posted = True
        after = _submission(t)
        comments = [x.get("comment") for x in after.get("submission_comments") or []]
        if (after.get("score") is None or abs(float(after["score"]) - t["score"]) > 1e-6
                or after.get("late_policy_status") != "none"
                or (t["comment"] and t["comment"] not in comments)
                or (before["needs_post"] and not after.get("posted_at"))):
            raise RuntimeError("read-back did not match the requested score, late status, comment or posting")
    except Exception as exc:
        raise _uncertain(t, exc) from exc
    return {"target": t, "changed": True, "verified": True, "score": after.get("score"),
            "late": after.get("late"), "late_policy_status": after.get("late_policy_status"),
            "posted_for_student": posted, "posted_at": after.get("posted_at")}


def _post_for_student(t: dict[str, Any]) -> None:
    """Post this one student's grade on a manually posted assignment; other students are untouched."""
    data = api.request_graphql(POST_GRADES_MUTATION, {"assignmentId": str(t["assignment_id"]),
                                                      "studentIds": [str(t["canvas_user_id"])]})
    result = (data or {}).get("postAssignmentGrades") or {}
    if result.get("errors") or not result.get("progress"):
        raise RuntimeError("Canvas did not accept the grade posting request.")
    for delay in POST_POLL_SECONDS:  # posting runs as a background Canvas job
        _sleep(delay)
        if _submission(t).get("posted_at"):
            return
    raise RuntimeError("the grade was not posted within the wait period")

def rewrite_comment(args: dict[str, Any]) -> dict[str, Any]:
    t = target(args, apply=True)
    if t["operation"] != "comment_rewrite":
        raise ValueError("This tool rewrites only comment_rewrite operations.")
    require_approval(t, args["confirmation"])
    if preflight(t)["already_restored"]:
        return {"target": t, "changed": False, "verified": True}
    c, a, u = t["course_id"], t["assignment_id"], t["canvas_user_id"]
    try:
        api.request_api("PUT", f"/api/v1/courses/{c}/assignments/{a}/submissions/{u}/comments/{t['comment_id']}",
                        data={"comment": t["new_comment"]})
        after = [x for x in _submission(t).get("submission_comments") or [] if x.get("id") == t["comment_id"]]
        if len(after) != 1 or after[0].get("comment") != t["new_comment"]:
            raise RuntimeError("read-back did not show the rewritten comment")
    except Exception as exc:
        raise _uncertain(t, exc) from exc
    return {"target": t, "changed": True, "verified": True}


def delete_duplicate_upload(args: dict[str, Any]) -> dict[str, Any]:
    t = target(args, apply=True)
    if t["operation"] != "duplicate_upload_delete":
        raise ValueError("This tool deletes only duplicate_upload_delete operations.")
    require_approval(t, args["confirmation"])
    if preflight(t)["already_restored"]:
        return {"target": t, "changed": False, "verified": True}
    try:
        api.request_api("DELETE", f"/api/v1/files/{t['file_id']}")
        if any(f.get("id") == t["file_id"] for f in _student_files_named(t)):
            raise RuntimeError("the file is still listed in the student's files")
    except Exception as exc:
        raise _uncertain(t, exc) from exc
    return {"target": t, "changed": True, "verified": True, "deleted_file_id": t["file_id"]}


RUNNERS = {
    "canvas_preview_student_record_restore": preview,
    "canvas_restore_quiz_attempt": restore_quiz_attempt,
    "canvas_restore_file_submission": restore_file_submission,
    "canvas_restore_submission_grade": restore_submission_grade,
    "canvas_restore_comment_rewrite": rewrite_comment,
    "canvas_restore_duplicate_upload_delete": delete_duplicate_upload,
}


def run(name: str, args: dict[str, Any]) -> Any:
    return RUNNERS[name](args)


def tools() -> list[dict[str, Any]]:
    ids = {k: {"type": "integer", "minimum": 1} for k in ("course_id", "canvas_user_id", "assignment_id")}
    quiz = {"quiz_id": {"type": "integer", "minimum": 1},
            "answers": {"type": "array", "minItems": 1, "maxItems": MAX_QUIZ_QUESTIONS,
                        "items": {"type": "object", "additionalProperties": False,
                                  "required": ["question_id", "answer_id"],
                                  "properties": {"question_id": {"type": "integer", "minimum": 1},
                                                 "answer_id": {"type": "integer", "minimum": 1}}}},
            "expected_score": {"type": "number", "minimum": 0}}
    file = {"file_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            "size": {"type": "integer", "minimum": 1, "maximum": MAX_RESTORE_FILE_BYTES}}
    grade = {"score": {"type": "number", "minimum": 0},
             "comment": {"type": "string", "maxLength": MAX_COMMENT_CHARS}}
    rewrite = {"comment_id": {"type": "integer", "minimum": 1},
               "old_comment": {"type": "string", "minLength": 1, "maxLength": MAX_COMMENT_CHARS},
               "new_comment": {"type": "string", "minLength": 1, "maxLength": MAX_COMMENT_CHARS}}
    duplicate = {"file_id": {"type": "integer", "minimum": 1},
                 "file_name": {"type": "string", "minLength": 1, "maxLength": 255},
                 "size": {"type": "integer", "minimum": 1, "maximum": MAX_RESTORE_FILE_BYTES}}
    confirm = {"confirmation": {"type": "string"}}

    def schema(op: str, props: dict[str, Any], write: bool) -> dict[str, Any]:
        properties = {"operation": {"type": "string", "enum": [op]}, **ids, **props, **(confirm if write else {})}
        return {"type": "object", "properties": properties, "required": list(properties),
                "additionalProperties": False}

    preview_props = {"operation": {"type": "string", "enum": list(OPERATIONS)}, **ids, **quiz, **file, **grade, **rewrite, **duplicate}
    preview_schema = {"type": "object", "properties": preview_props,
                      "required": ["operation", "course_id", "canvas_user_id", "assignment_id"],
                      "additionalProperties": False}
    result = [{"name": "canvas_preview_student_record_restore", "description": GUIDANCE,
               "inputSchema": preview_schema,
               "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}}]
    for name, op, props in (("canvas_restore_quiz_attempt", "quiz_attempt", quiz),
                            ("canvas_restore_file_submission", "file_submission", file),
                            ("canvas_restore_submission_grade", "grade", grade),
                            ("canvas_restore_comment_rewrite", "comment_rewrite", rewrite),
                            ("canvas_restore_duplicate_upload_delete", "duplicate_upload_delete", duplicate)):
        result.append({"name": name, "description": GUIDANCE, "inputSchema": schema(op, props, True),
                       "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}})
    return result

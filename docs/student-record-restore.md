# Student record restore

Restores one student's lost assignment records (Classic Quiz attempts, PDF file submissions, scores and comments) from a trusted backup such as a Canvas test-instance copy, for example after a user merge leaves the work behind.

## Tools

| Tool | Effect |
| --- | --- |
| `canvas_preview_student_record_restore` | Read-only checks; returns the approval fingerprint and confirmation. |
| `canvas_restore_quiz_attempt` | Temporary student-only override, then start, answer and complete the quiz as the student with the exact backed-up answers; the override is always deleted and the automatic score is verified. |
| `canvas_restore_file_submission` | Submit-for-student of one PDF under `CANVAS_RECORD_RESTORE_ROOT` matching the approved size and SHA-256, inside the same temporary student-only window (10 minutes, always deleted and verified) (Canvas refuses proxy submissions to a locked assignment). The verified bytes are always uploaded fresh; files already in the student's folder are never reused. |
| `canvas_restore_submission_grade` | Set the score if empty, late status `none`, and one comment. On an assignment with a manual post policy, also post the grade for this one student only (GraphQL `postAssignmentGrades` with `onlyStudentIds`) and verify `posted_at`; other students' posting is untouched. Rerunning an already-graded but unposted step only posts. |
| `canvas_restore_comment_rewrite` | Replace the exact text of one comment this API user wrote on the restored submission (for example to put the instructor's original feedback first). Never edits another person's comment; refuses if the text changed. |
| `canvas_restore_duplicate_upload_delete` | Delete one restore upload left in the student's files that is attached to none of the student's submissions, only when the assignment's submission already holds a same-size copy. The submitted copy is never deleted. |

## Policy

Version 16 adds `approved_student_record_restore_grants`, a list of SHA-256 fingerprints over the Canvas origin and every target field. Versions 1–15 still load with an empty list.

## Limits

Canvas records the restore time as the submission time, and activity history is not restored. Quiz replay supports only multiple-choice and true/false questions and needs the account-level "become other users" permission. Existing submissions and different existing scores are never overwritten.

"""Move one exact Canvas section between its home shell and an approved parent."""

import hashlib
import json

from canvas_mcp import server as api


POLICY_KEY = "approved_section_crosslisting_fingerprints"
# Distinct tool names fix direction and separate forward and reverse approvals.
OPERATIONS = {
    "canvas_preview_section_crosslist": ("crosslist", False),
    "canvas_crosslist_section": ("crosslist", True),
    "canvas_preview_section_uncrosslist": ("uncrosslist", False),
    "canvas_uncrosslist_section": ("uncrosslist", True),
}
ID = {"type": "integer", "minimum": 1}
COUNT = {"type": "integer", "minimum": 0}
MEMBER = {"section_id": ID, "home_course_id": ID, "students": COUNT}


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": sorted(properties),
            "additionalProperties": False}


FIELDS = {"account_id": ID, "root_account_id": ID, "term_id": ID,
          "parent_course_id": ID, "home_course_id": ID, "section_id": ID,
          "students": COUNT, "parent_members": {"type": "array", "minItems": 1,
          "maxItems": 99, "items": object_schema(MEMBER)}}


def tools():
    result = []
    for name, (direction, write) in OPERATIONS.items():
        fields = FIELDS | ({"confirmation": {"type": "string"}} if write else {})
        result.append({"name": name, "description":
            f"{direction} one section. Supply all other expected parent members, including its home "
            "section, with their original course IDs and enrollment counts. Preview checks live state. "
            "Writes require explicit direction-specific authorization, exact preview confirmation, "
            "an enabled temporary target fingerprint and MCP-client approval. Inspect uncertain outcomes.",
            "inputSchema": object_schema(fields), "annotations": {"readOnlyHint": not write,
            "destructiveHint": write, "idempotentHint": not write}})
    return result


def students(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected a nonnegative student count.")
    return value


def target(args, write):
    if not isinstance(args, dict) or set(args) != set(FIELDS) | ({"confirmation"} if write else set()):
        raise ValueError("Supply exactly the documented cross-list target.")
    t = {k: api.require_positive_id(args[k], k) for k in FIELDS if FIELDS[k] is ID}
    t["students"] = students(args["students"])
    members = args["parent_members"]
    if not isinstance(members, list) or not 1 <= len(members) <= 99:
        raise ValueError("Expected the other members of one parent course.")
    checked = []
    for m in members:
        if not isinstance(m, dict) or set(m) != set(MEMBER):
            raise ValueError("Incomplete parent member.")
        checked.append({"section_id": api.require_positive_id(m["section_id"], "section_id"),
                        "home_course_id": api.require_positive_id(m["home_course_id"], "home_course_id"),
                        "students": students(m["students"])})
    homes = [m["home_course_id"] for m in checked] + [t["home_course_id"]]
    ids = [m["section_id"] for m in checked] + [t["section_id"]]
    if (t["parent_course_id"] == t["home_course_id"] or t["parent_course_id"] not in homes[:-1]
            or len(set(homes)) != len(homes) or len(set(ids)) != len(ids)):
        raise ValueError("Expected one parent home section and distinct source courses and sections.")
    t["parent_members"] = sorted(checked, key=lambda m: m["section_id"])
    return t


def course(t, course_id, states):
    c = api.api_get(f"/api/v1/courses/{course_id}")
    if (not isinstance(c, dict) or c.get("id") != course_id or c.get("account_id") != t["account_id"]
            or c.get("root_account_id") != t["root_account_id"] or c.get("enrollment_term_id") != t["term_id"]
            or c.get("workflow_state") not in states):
        raise ValueError("Course identity, account, term or workflow state differs from the target.")


def members(course_id):
    rows = api.provisioning_list(f"/api/v1/courses/{course_id}/sections", {"include[]": "total_students"})
    result = {}
    for row in rows:
        if row.get("course_id") != course_id or "nonxlist_course_id" not in row:
            raise ValueError("Canvas did not confirm section ownership or cross-list origin.")
        origin = row["nonxlist_course_id"]
        home = course_id if origin is None else api.require_positive_id(origin, "nonxlist_course_id")
        result[row["id"]] = (home, students(row.get("total_students")))
    return result


def snapshot(t):
    parent, home, section = t["parent_course_id"], t["home_course_id"], t["section_id"]
    p = members(parent)
    h = members(home)
    active = {"unpublished", "available"}
    course(t, parent, active)
    course(t, home, active if h else active | {"deleted"})
    expected = {m["section_id"]: (m["home_course_id"], m["students"]) for m in t["parent_members"]}
    entry = (home, t["students"])
    if p == expected and h == {section: entry}:
        return "home"
    if p == expected | {section: entry} and not h:
        return "parent"
    raise ValueError("Current section sets, origins or student counts differ from the approved target.")


def run(name, args):
    direction, write = OPERATIONS[name]
    t = target(args, write)
    binding = {"operation": direction, "origin": api.canvas_base_url(), "target": t}
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    confirmation = f"APPROVE CANVAS SECTION {direction.upper()} {digest}"
    if write:
        policy = api.write_policy()
        if not policy["enabled"] or digest not in policy.get(POLICY_KEY, []):
            raise PermissionError("This exact section operation lacks local policy approval.")
        if args["confirmation"] != confirmation:
            raise PermissionError("Section confirmation differs from the exact preview.")
    state = snapshot(t)
    desired = "parent" if direction == "crosslist" else "home"
    if not write:
        return {"target": t, "direction": direction, "current_state": state, "desired_state": desired,
                "approval_fingerprint": digest, "confirmation": confirmation, "read_only": True}
    changed = state != desired
    if changed:
        path = f"/api/v1/sections/{t['section_id']}/crosslist"
        try:
            if direction == "crosslist":
                api.request_api("POST", f"{path}/{t['parent_course_id']}")
            else:
                api.request_api("DELETE", path)
            if snapshot(t) != desired:
                raise ValueError("Independent read-back did not confirm the section move.")
        except Exception as exc:
            raise RuntimeError(f"Inspect section {t['section_id']} and both courses before any retry. "
                               "Canvas may already have moved the section.") from exc
    return {"target": t, "direction": direction, "state": desired, "verified": True, "changed": changed}

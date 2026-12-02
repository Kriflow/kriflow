"""Publish stages (ADR 0007): the core holds the gate, the connector says what goes out.

A publish connector answers two calls. `preview` gets `inputs` (the stage's input file names),
`params` (the stage's, less `metadata`), `metadata` (the frontmatter of the run file
`params.metadata` names, else {}) and `edits` (the gate's, by field key), and answers
`{fields: [{key, label, value, editable, hint}], problems: [str]}` with the edits applied to its
editable fields. `publish` gets `fields` (every value as confirmed, by key), `idempotency_key`
and `input_path`/`input_paths`, posts exactly those values, and answers `url` or `links`
(platform to URL), and optionally `id`, `status` (published, scheduled), `failed` (platform to
error; a post with failures and no links fails the stage), `public` (true when it went out for
everyone to see, now or at its time; false when the platform keeps it from them, as a draft or a
private or unlisted video), `scheduled_for` (the ISO 8601 time a scheduled post goes live), and
the results of a follow-up it makes on each post once it is up, which never fails the post:
`comments` (platform to the follow-up's id) and `comment_failed` (platform to why it failed; a
reason that asks to sign in again, or holds `auth_failed`, is a sign-in lacking a permission,
which the Needs-you page names, see `signs_in_again`).
It may answer a long job instead (`job_id` and `poll`), whose last answer carries the same. The
core shows the fields at the gate, lets the person edit the editable ones, refuses to go on while
there are problems, and records the values confirmed. Every publish connector is a Connector Package
answering both as MCP tools, as the publish packages in `connectors/` do.

A package whose `publish` resumes safely declares the `safe_resume` capability: called again with
the same key after an interruption, it checks the platform first, answers `already_posted: true`
beside the links when it finds the post an earlier try made (posting nothing), and fails with an
error starting `unsure:` and the reason when it cannot tell whether that try posted, never
posting blind. The core calls an interrupted publish again only for such a package; for any other,
and on any `unsure:` answer, the stage waits at the "Did this post go out?" gate, whose It posted
records the links a person found, and whose Post it now calls again under a new key, so the
package starts afresh.

A publish connector may also offer the `outcomes` Capability, naming its `primary_metric` in its
Manifest: `outcomes` gets `posts`, every publish record of a world as `{connector, id, links}`
(`id` the post's as its connector answered it, else the record's path), and answers
`{post_id: {metric: number}}` for the posts it can read, whoever posted them: a package may claim
another's posts by their links. Beside the numbers a post may carry `visible` (true when everyone
can see it on the platform now) and `visibility_label` (the platform's own word for that, such as
"unlisted", shown in notices) and `curves`: named lists of [x, y] points, such as a retention
curve, stored as answered and never added up like numbers. The answer's `_notice` says what it
could not read and how to fix it.
Core decides on the booleans alone; the words stay the connector's.
"""

import re
from typing import Any


def checked_preview(raw: Any) -> dict[str, Any]:
    """A connector's `preview` answer, checked: well-formed fields in, anything else a problem."""
    if not isinstance(raw, dict) or not isinstance(raw.get("fields"), list):
        return {"fields": [], "problems": [f"preview answered without fields: {raw!r}"[:300]]}
    fields, problems = [], [str(p) for p in raw.get("problems") or []]
    for f in raw["fields"]:
        if isinstance(f, dict) and isinstance(f.get("key"), str) and f["key"]:
            fields.append(
                {
                    "key": f["key"],
                    "label": str(f.get("label") or f["key"]),
                    "value": f.get("value"),
                    "editable": f.get("editable") is True,
                    "hint": str(f.get("hint") or ""),
                }
            )
        else:
            problems.append(f"preview answered a field without a key: {f!r}"[:300])
    return {"fields": fields, "problems": problems}


def result(connector: str, response: dict[str, Any]) -> dict[str, Any]:
    """What came back, normalized: `status` (published or scheduled), `links` (platform
    to URL), `id` (the post or scheduler job), `failed` (platform to error), `public` and
    `scheduled_for` (None when the connector does not say), `already_posted` (an earlier try
    made the post; nothing new went out) and `recorded_by` (`person` when someone answered the
    "Did this post go out?" gate with the links), `comments` and `comment_failed` (a follow-up's
    id or why it failed, by platform)."""
    links = _by_platform(response.get("links"))
    if response.get("url"):
        links.setdefault(connector, str(response["url"]))
    status = "scheduled" if response.get("status") == "scheduled" else "published"
    public, when, by = (
        response.get("public"),
        response.get("scheduled_for"),
        response.get("recorded_by"),
    )
    return {
        "status": status,
        "links": links,
        "id": response.get("id"),
        "failed": _by_platform(response.get("failed")),
        "public": public if isinstance(public, bool) else None,
        "scheduled_for": when if isinstance(when, str) and when else None,
        "already_posted": response.get("already_posted") is True,
        "recorded_by": by if isinstance(by, str) else None,
        "comments": _by_platform(response.get("comments")),
        "comment_failed": _by_platform(response.get("comment_failed")),
    }


def _by_platform(value: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}


def signs_in_again(reason: str) -> bool:
    """A follow-up failed because the sign-in lacks a permission: its reason asks to sign in
    again, or holds `auth_failed` as a refused tool call does (oauth.is_auth_failure)."""
    return re.search(r"\bauth_failed\b|\bsign in\b[^.;]*\bagain\b", reason, re.I) is not None


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(map(str, value))
    return "" if value is None else str(value)


def markdown(connector: str, fields: list[dict[str, Any]], out: dict[str, Any]) -> str:
    """The publish artifact body: what went out and where it landed. The links are in the body
    because the graph reads bodies, not frontmatter."""
    values = {f["key"]: f["value"] for f in fields}
    title = str(values.get("title") or f"Posted to {connector}")
    sent = [f"- {f['label']}: {_text(f['value']) or f['hint'] or 'none'}" for f in fields]
    if out["links"]:
        landed = [f"- {p}: {url}" for p, url in out["links"].items()]
    else:
        landed = [f"- no link yet: {connector} job {out['id']} is {out['status']}"]
    landed += [f"- {p} failed: {error}" for p, error in out["failed"].items()]
    landed += [f"- {p} comment: {id_}" for p, id_ in out["comments"].items()]
    landed += [f"- {p} comment failed: {why}" for p, why in out["comment_failed"].items()]
    if out.get("already_posted"):
        landed.append("- found the post an earlier try made; nothing new went out")
    if out.get("recorded_by") == "person":
        landed.append("- recorded by a person, who found the post and gave its links")
    return (
        f"# {title}\n\nSent to {connector}:\n\n"
        + "\n".join(sent)
        + "\n\nWhere it landed:\n\n"
        + "\n".join(landed)
        + "\n"
    )

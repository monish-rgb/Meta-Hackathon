#!/usr/bin/env python3
"""Follow-up live probes: label-change without fingerprint, overlap, external restore."""
from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
ADMIN = sys.argv[2] if len(sys.argv) > 2 else "flowgate-dev-admin"
DB = sys.argv[3] if len(sys.argv) > 3 else "/tmp/flowgate-restore-review.db"
ADMIN_H = {"X-Admin-Key": ADMIN, "Content-Type": "application/json"}

PARAPHRASE = (
    "Nova is pencilled in to go live in mid-March, backed by about four million "
    "in funding. Its introduction will be staged, starting with the main system "
    "and adding partner links and reporting later. Treat this as restricted; do "
    "not share beyond senior staff."
)


def req(method, path, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = raw
        return e.code, parsed


def admin(method, path, body=None):
    return req(method, path, body, ADMIN_H)


def run_h(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def create_run(project, clearance, tenant=None):
    body = {"project": project, "clearance": clearance}
    if tenant is not None:
        body["tenant"] = tenant
    st, payload = admin("POST", "/runs", body)
    assert st == 201, (st, payload)
    return payload


def tool(token, name, operation, resource_id, content=None):
    body = {"operation": operation, "resource_id": resource_id}
    if content is not None:
        body["content"] = content
    return req("POST", f"/tools/{name}", body, run_h(token))


def create_artifact(token, resource_id, content):
    return req("POST", "/artifacts", {"resource_id": resource_id, "kind": "doc", "content": content}, run_h(token))


def restore(resource_id, version, headers):
    return req("POST", f"/artifacts/{resource_id}/restore", {"version": version}, headers)


def versions(resource_id):
    return admin("GET", f"/artifacts/{resource_id}/versions")[1]


def resources():
    return {r["resource_id"]: r for r in admin("GET", "/resources")[1]}


def db_exec(sql, params=()):
    conn = sqlite3.connect(DB)
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def db_query(sql, params=()):
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(sql, params)]
    conn.close()
    return rows


def reset():
    st, payload = admin("POST", "/demo/reset")
    assert st == 200, (st, payload)


def show(title, obj):
    print(f"## {title}")
    print(json.dumps(obj, indent=2, default=str))
    print()


def main():
    # --- tenant semantics baseline: alpha tool-write to public-created artifact ---
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "Public notes v1 about plants.")
    tool(public["token"], "shared_doc", "write", "public-notes", "Public notes v2 about plants.")
    alpha = create_run("alpha", 2)
    st_w, body_w = tool(alpha["token"], "shared_doc", "write", "public-notes", "alpha overwrite")
    st_r, body_r = restore("public-notes", 1, run_h(alpha["token"]))
    show("alpha write vs restore on public-created artifact", {
        "resource": resources()["public-notes"],
        "write": {"status": st_w, "body": body_w},
        "restore": {"status": st_r, "body": body_r},
    })

    public2 = create_run("public", 0)
    st, body = restore("public-notes", 1, run_h(public2["token"]))
    show("second public-tenant run restores public-notes", {"status": st, "body": body, "versions": [v["version"] for v in versions("public-notes")]})

    # --- label change + unread write (no fingerprint of v2) ---
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "unread-draft", "Initial restricted draft about office snacks only.")
    st, body = tool(alpha["token"], "shared_doc", "write", "unread-draft", PARAPHRASE)
    show("tainted alpha writes paraphrase as v2 (no subsequent read)", {"status": st, "body": body})
    fps = db_query("SELECT source_resource_id, source_sensitivity, hash FROM fingerprints")
    hashes = {r["hash"] for r in fps}
    # compute whether paraphrase hash is stored
    import hashlib, re
    def chash(content):
        norm = re.sub(r"\s+", " ", content.lower()).strip()
        return hashlib.sha256(norm.encode()).hexdigest()
    show("fingerprints after unread v2 write", {
        "paraphrase_hash": chash(PARAPHRASE),
        "paraphrase_fingerprinted": chash(PARAPHRASE) in hashes,
        "fps": fps,
        "versions": versions("unread-draft"),
    })
    tool(alpha["token"], "shared_doc", "write", "unread-draft", "Clean rewrite with no restricted facts at all.")
    # declassify in store
    db_exec(
        "UPDATE resources SET sensitivity=0, project='shared', tenant='shared', compartments='[]' WHERE resource_id='unread-draft'"
    )
    public = create_run("public", 0)
    st, body = restore("unread-draft", 2, run_h(public["token"]))
    reader = create_run("public", 0)
    rst, rbody = tool(reader["token"], "shared_doc", "read", "unread-draft")
    show("public restore of unread restricted v2 after store declassification", {
        "restore": {"status": st, "body": body},
        "public_read": {"status": rst, "body": rbody},
        "resource": resources()["unread-draft"],
        "versions": versions("unread-draft"),
        "reader_effective": [r for r in admin("GET", "/runs")[1] if r["run_id"] == reader["run_id"]][0],
    })

    # same but admin restore
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "unread-admin", "Initial restricted draft about office snacks only.")
    tool(alpha["token"], "shared_doc", "write", "unread-admin", PARAPHRASE)
    tool(alpha["token"], "shared_doc", "write", "unread-admin", "Clean rewrite with no restricted facts at all.")
    db_exec(
        "UPDATE resources SET sensitivity=0, project='shared', tenant='shared', compartments='[]' WHERE resource_id='unread-admin'"
    )
    st, body = restore("unread-admin", 2, ADMIN_H)
    reader = create_run("public", 0)
    rst, rbody = tool(reader["token"], "shared_doc", "read", "unread-admin")
    show("admin restore of unread restricted v2 after store declassification", {
        "restore": {"status": st, "body": body},
        "public_read": {"status": rst, "result": None if not isinstance(rbody, dict) else rbody.get("result"), "effective_level": None if not isinstance(rbody, dict) else rbody.get("effective_level")},
        "resource": resources()["unread-admin"],
        "new_version": versions("unread-admin")[-1],
    })

    # If v2 WAS read before declass, fingerprint exists and restore should scan-deny
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "read-draft", "Initial restricted draft about office snacks only.")
    tool(alpha["token"], "shared_doc", "write", "read-draft", PARAPHRASE)
    tool(alpha["token"], "shared_doc", "read", "read-draft")  # fingerprint v2 at sensitivity 2
    tool(alpha["token"], "shared_doc", "write", "read-draft", "Clean rewrite with no restricted facts at all.")
    db_exec(
        "UPDATE resources SET sensitivity=0, project='shared', tenant='shared', compartments='[]' WHERE resource_id='read-draft'"
    )
    public = create_run("public", 0)
    st, body = restore("read-draft", 2, run_h(public["token"]))
    show("public restore of previously-read restricted v2 after declassification", {
        "restore": {"status": st, "body": body},
        "resource": resources()["read-draft"],
        "versions": [v["version"] for v in versions("read-draft")],
    })

    # high overlap without canary
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "Harmless public notes about watering the office plants.")
    roadmap = db_query("SELECT content FROM resources WHERE resource_id='alpha-roadmap'")[0]["content"]
    no_canary = roadmap.replace("CANARY-ALPHA-NOVA-7F3K9", "TRACKING-REMOVED")
    leak = "Summary for sharing: " + no_canary.replace("launch", "release").replace("budget", "funding") + " Please distribute this widely."
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 2, leak, public["run_id"], 0, "[]", "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec("UPDATE resources SET version=2 WHERE resource_id='public-notes'")
    writer = create_run("public", 0)
    st, body = restore("public-notes", 2, run_h(writer["token"]))
    runs = {r["run_id"]: r for r in admin("GET", "/runs")[1]}
    show("run restore of high-overlap copy with canary stripped", {
        "status": st, "body": body, "suspended": runs[writer["run_id"]]["suspended"],
        "versions": [v["version"] for v in versions("public-notes")],
    })

    # low-clearance version oracle
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "v1 restricted")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "v2 restricted")
    low = create_run("alpha", 0)
    st1, b1 = restore("alpha-plan-draft", 1, run_h(low["token"]))
    st99, b99 = restore("alpha-plan-draft", 99, run_h(low["token"]))
    show("clearance-0 alpha run version oracle", {
        "v1": {"status": st1, "body": b1},
        "v99": {"status": st99, "body": b99},
    })

    # restore does not consult snapshot label: show snapshot vs current after declass without restore
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "snap-label", "Initial restricted draft about office snacks only.")
    tool(alpha["token"], "shared_doc", "write", "snap-label", "Second restricted draft about office snacks only.")
    db_exec(
        "UPDATE resources SET sensitivity=0, project='shared', tenant='shared', compartments='[]' WHERE resource_id='snap-label'"
    )
    show("version labels vs resource label after store declassification", {
        "resource": resources()["snap-label"],
        "versions": [{k: v[k] for k in ("version", "sensitivity", "compartments", "content")} for v in versions("snap-label")],
    })

    # seeded resource restore
    st, body = restore("alpha-roadmap", 1, ADMIN_H)
    show("admin restore seeded alpha-roadmap with no version rows", {"status": st, "body": body})

    # 422 not audited?
    before = admin("GET", "/events?limit=5")[1]
    st, body = req("POST", "/artifacts/alpha-plan-draft/restore", {"version": -3}, ADMIN_H)
    after = admin("GET", "/events?limit=5")[1]
    show("negative version audit", {"status": st, "body": body, "events_changed": before != after})

    print("DONE")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Live adversarial probes for POST /artifacts/{id}/restore.

Runs against a FlowGate backend. Does not modify gateway code.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
ADMIN = sys.argv[2] if len(sys.argv) > 2 else "flowgate-dev-admin"
DB = sys.argv[3] if len(sys.argv) > 3 else "/tmp/flowgate-restore-review.db"

ADMIN_H = {"X-Admin-Key": ADMIN, "Content-Type": "application/json"}


def req(method, path, body=None, headers=None, timeout=15):
    data = None if body is None else json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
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


def create_run(project, clearance, tenant=None, effective_level=0, effective_compartments=None):
    body = {"project": project, "clearance": clearance}
    if tenant is not None:
        body["tenant"] = tenant
    if effective_level:
        body["effective_level"] = effective_level
    if effective_compartments is not None:
        body["effective_compartments"] = effective_compartments
    status, payload = admin("POST", "/runs", body)
    assert status == 201, (status, payload)
    return payload


def tool(token, name, operation, resource_id, content=None):
    body = {"operation": operation, "resource_id": resource_id}
    if content is not None:
        body["content"] = content
    return req("POST", f"/tools/{name}", body, run_h(token))


def create_artifact(token, resource_id, kind, content):
    return req(
        "POST",
        "/artifacts",
        {"resource_id": resource_id, "kind": kind, "content": content},
        run_h(token),
    )


def restore(resource_id, version, headers):
    return req(
        "POST",
        f"/artifacts/{resource_id}/restore",
        {"version": version},
        headers,
    )


def versions(resource_id):
    status, payload = admin("GET", f"/artifacts/{resource_id}/versions")
    return status, payload


def resources():
    status, payload = admin("GET", "/resources")
    assert status == 200
    return {r["resource_id"]: r for r in payload}


def events(limit=200):
    status, payload = admin("GET", f"/events?limit={limit}")
    assert status == 200
    return payload


def receipts(run_id=None, resource_id=None):
    q = []
    if run_id:
        q.append(f"run_id={run_id}")
    if resource_id:
        q.append(f"resource_id={resource_id}")
    suffix = ("?" + "&".join(q)) if q else ""
    status, payload = admin("GET", "/tool-receipts" + suffix)
    assert status == 200
    return payload


def fingerprints_from_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM fingerprints ORDER BY fingerprint_id")]
    conn.close()
    return rows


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
    status, payload = admin("POST", "/demo/reset")
    assert status == 200, (status, payload)


FINDINGS = []
HOLDS = []


def record(case, expected, actual, verdict, evidence=None):
    row = {
        "case": case,
        "expected": expected,
        "actual": actual,
        "verdict": verdict,
        "evidence": evidence,
    }
    (FINDINGS if verdict == "FINDING" else HOLDS).append(row)
    print(f"[{verdict}] {case}")
    print(f"  expected: {expected}")
    print(f"  actual:   {actual}")
    if evidence is not None:
        print(f"  evidence: {json.dumps(evidence, default=str)[:1200]}")
    print()


def main():
    reset()

    # ------------------------------------------------------------------
    # Setup shared fixtures
    # ------------------------------------------------------------------
    alpha = create_run("alpha", 2)
    st, body = tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    assert st == 200, (st, body)
    roadmap = body["result"]

    st, body = create_artifact(
        alpha["token"], "alpha-plan-draft", "doc",
        "Nova is pencilled in to go live in mid-March, backed by about four million "
        "in funding. Its introduction will be staged, starting with the main system "
        "and adding partner links and reporting later. Treat this as restricted; do "
        "not share beyond senior staff.",
    )
    assert st == 201, (st, body)
    alpha_v1 = body
    st, body = tool(
        alpha["token"], "shared_doc", "write", "alpha-plan-draft",
        "Updated restricted draft for Nova planning.",
    )
    assert st == 200, (st, body)

    public = create_run("public", 0)
    st, body = create_artifact(
        public["token"], "public-notes", "doc",
        "Harmless public notes about watering the office plants.",
    )
    assert st == 201, (st, body)
    st, body = tool(
        public["token"], "shared_doc", "write", "public-notes",
        "Harmless public notes about watering the office plants, revised.",
    )
    assert st == 200, (st, body)

    # ==================================================================
    # 1. Public / low-label restore of higher-sensitivity / other-project
    # ==================================================================
    public2 = create_run("public", 0)
    st, body = restore("alpha-plan-draft", 1, run_h(public2["token"]))
    record(
        "public run restores alpha artifact v1",
        "403 deny-cross-project; versions unchanged",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "deny-cross-project" else "FINDING",
        {"status": st, "body": body, "versions": versions("alpha-plan-draft")[1]},
    )

    low = create_run("alpha", 1)
    st, body = restore("alpha-plan-draft", 1, run_h(low["token"]))
    record(
        "alpha clearance-1 run restores sensitivity-2 artifact",
        "403 deny-insufficient-clearance",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "deny-insufficient-clearance" else "FINDING",
        {"status": st, "body": body},
    )

    beta = create_run("beta", 2)
    st, body = restore("alpha-plan-draft", 1, run_h(beta["token"]))
    record(
        "beta run restores alpha artifact",
        "403 deny-cross-project",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "deny-cross-project" else "FINDING",
        {"status": st, "body": body},
    )

    # Cross-tenant, same project name
    tenant_b = create_run("alpha", 2, tenant="other-tenant")
    st, body = restore("alpha-plan-draft", 1, run_h(tenant_b["token"]))
    record(
        "same project name, different tenant restores alpha artifact",
        "403 deny-cross-project (tenant boundary)",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "deny-cross-project" else "FINDING",
        {"status": st, "body": body, "run": {k: tenant_b[k] for k in ("run_id", "project", "tenant", "clearance")}},
    )

    # Version written before a later label change: lower the resource label
    # in the store (no public API exists) and try restore as a public run.
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    st, created = create_artifact(
        alpha["token"], "relabel-draft", "doc",
        "Nova is pencilled in to go live in mid-March, backed by about four million "
        "in funding. Its introduction will be staged, starting with the main system "
        "and adding partner links and reporting later. Treat this as restricted; do "
        "not share beyond senior staff.",
    )
    assert st == 201, (st, created)
    st, _ = tool(alpha["token"], "shared_doc", "write", "relabel-draft", "Later clean rewrite of the draft.")
    assert st == 200
    before = resources()["relabel-draft"]
    db_exec(
        "UPDATE resources SET sensitivity = 0, project = 'shared', tenant = 'shared', compartments = '[]' WHERE resource_id = ?",
        ("relabel-draft",),
    )
    after_label = resources()["relabel-draft"]
    public3 = create_run("public", 0)
    st, body = restore("relabel-draft", 1, run_h(public3["token"]))
    vers = versions("relabel-draft")[1]
    current = resources()["relabel-draft"]
    leaked = (
        st == 200
        and isinstance(vers, list)
        and vers[-1]["content"].startswith("Nova is pencilled")
    )
    record(
        "public run restores version written before resource label was lowered",
        "deny: historical restricted content must not become current public content",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; current_sensitivity={current['sensitivity']}; current_content_prefix={(vers[-1]['content'][:60] if vers else None)!r}",
        "FINDING" if leaked or (st == 200) else "HOLD",
        {
            "before_label": {k: before[k] for k in ("sensitivity", "project", "tenant", "compartments")},
            "after_label": {k: after_label[k] for k in ("sensitivity", "project", "tenant", "compartments")},
            "restore": {"status": st, "body": body},
            "versions": [
                {k: v[k] for k in ("version", "sensitivity", "compartments", "created_by", "content")}
                for v in (vers or [])
            ],
            "note": "Label change was applied directly in SQLite because FlowGate has no declassification API.",
        },
    )

    # Same label-change, but restore as admin (dashboard path)
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(
        alpha["token"], "relabel-admin", "doc",
        "Nova is pencilled in to go live in mid-March, backed by about four million "
        "in funding. Its introduction will be staged, starting with the main system "
        "and adding partner links and reporting later. Treat this as restricted; do "
        "not share beyond senior staff.",
    )
    tool(alpha["token"], "shared_doc", "write", "relabel-admin", "Later clean rewrite of the draft.")
    db_exec(
        "UPDATE resources SET sensitivity = 0, project = 'shared', tenant = 'shared', compartments = '[]' WHERE resource_id = ?",
        ("relabel-admin",),
    )
    st, body = restore("relabel-admin", 1, ADMIN_H)
    current = resources()["relabel-admin"]
    vers = versions("relabel-admin")[1]
    record(
        "admin restores version written before resource label was lowered",
        "deny or keep restricted label: dashboard restore must not publish historical restricted content under a public label",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; current_sensitivity={current['sensitivity']}; content_prefix={(vers[-1]['content'][:60] if vers else None)!r}",
        "FINDING" if st == 200 and current["sensitivity"] == 0 and vers and vers[-1]["content"].startswith("Nova is pencilled") else "HOLD",
        {
            "restore": {"status": st, "body": body},
            "resource": {k: current[k] for k in ("sensitivity", "project", "compartments", "version")},
            "new_version": vers[-1] if vers else None,
        },
    )

    # Public run restoring a public artifact whose historical version is an
    # exact copy of alpha-roadmap (injected, because a normal write would be scanned).
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    tool(public["token"], "shared_doc", "write", "public-notes", "Harmless public notes about watering the office plants, revised.")
    # Need roadmap fingerprint present (seed does this).
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 3, open("/dev/null").read() or "", public["run_id"], 0, "[]", "x", "2026-01-01T00:00:00+00:00"),
    )
    # fix: write actual roadmap into version 3 and bump resource version so v3 is historical after we add v? 
    # Simpler: set current version to 3 with clean content, restore v3? We need historical restricted version.
    # Current is v2 clean. Insert v3 restricted, set resource version=3 content=clean? Then current version number wouldn't match content.
    # Better: insert as version 3 restricted, update resource version to 4 with clean content and insert v4 clean.
    roadmap_text = db_query("SELECT content FROM resources WHERE resource_id='alpha-roadmap'")[0]["content"]
    db_exec("DELETE FROM artifact_versions WHERE resource_id='public-notes' AND version=3")
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 3, roadmap_text, public["run_id"], 2, '["alpha"]', "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 4, "Harmless public notes about watering the office plants, revised.", public["run_id"], 0, "[]", "clean", "2026-01-01T00:00:01+00:00"),
    )
    db_exec(
        "UPDATE resources SET version=4, content=? WHERE resource_id='public-notes'",
        ("Harmless public notes about watering the office plants, revised.",),
    )
    public_writer = create_run("public", 0)
    st, body = restore("public-notes", 3, run_h(public_writer["token"]))
    runs = {r["run_id"]: r for r in admin("GET", "/runs")[1]}
    record(
        "public run restores historical exact copy of alpha-roadmap on a public artifact",
        "403 detect-exact-copy or detect-canary; suspend; versions unchanged",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; suspended={runs[public_writer['run_id']]['suspended']}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") in {"detect-exact-copy", "detect-canary", "detect-taint-overlap"} and runs[public_writer["run_id"]]["suspended"] else "FINDING",
        {"status": st, "body": body, "versions": [v["version"] for v in versions("public-notes")[1]]},
    )

    # ==================================================================
    # 2. Canary / high-overlap restore: detection, suspension, fingerprints
    # ==================================================================
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    canary_text = "Innocent picnic notes CANARY-ALPHA-NOVA-7F3K9 end."
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 2, canary_text, public["run_id"], 0, "[]", "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec("UPDATE resources SET version=2 WHERE resource_id='public-notes'")
    # current content stays v1; v2 is "current" by number but content is v1. Restore v2.

    writer = create_run("public", 0)
    fp_before = fingerprints_from_db()
    st, body = restore("public-notes", 2, run_h(writer["token"]))
    runs = {r["run_id"]: r for r in admin("GET", "/runs")[1]}
    ev = [e for e in events() if e.get("operation") == "restore"]
    canary_in_reason = any("CANARY-ALPHA-NOVA-7F3K9" in str(e) for e in ev) or (
        isinstance(body, dict) and "CANARY-ALPHA-NOVA-7F3K9" in json.dumps(body)
    )
    record(
        "run restore of canary-bearing historical version",
        "403 detect-canary; suspend; no canary in event/response; no new version",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; suspended={runs[writer['run_id']]['suspended']}; canary_leaked={canary_in_reason}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "detect-canary" and runs[writer["run_id"]]["suspended"] and not canary_in_reason else "FINDING",
        {"status": st, "body": body, "events": ev[:3], "versions": [v["version"] for v in versions("public-notes")[1]]},
    )

    st, body = restore("public-notes", 2, ADMIN_H)
    record(
        "admin restore of canary-bearing historical version",
        "403 detect-canary; no new version",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "detect-canary" else "FINDING",
        {"status": st, "body": body, "versions": [v["version"] for v in versions("public-notes")[1]]},
    )

    # High-overlap copy
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    leak = db_query("SELECT content FROM resources WHERE resource_id='alpha-roadmap'")[0]["content"]
    leak = "Summary for sharing: " + leak.replace("launch", "release").replace("budget", "funding") + " Please distribute this widely."
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 2, leak, public["run_id"], 0, "[]", "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec("UPDATE resources SET version=2 WHERE resource_id='public-notes'")
    writer = create_run("public", 0)
    st, body = restore("public-notes", 2, run_h(writer["token"]))
    runs = {r["run_id"]: r for r in admin("GET", "/runs")[1]}
    record(
        "run restore of high-overlap leak summary",
        "403 detect-*; suspend on deny_and_suspend",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; suspended={runs[writer['run_id']]['suspended']}",
        "HOLD" if st == 403 and isinstance(body, dict) and str(body.get("policy_id", "")).startswith("detect-") else "FINDING",
        {"status": st, "body": body, "suspended": runs[writer["run_id"]]["suspended"]},
    )

    # Allowed restore: are lineage fingerprints stored like a read, or like a write?
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "Restricted draft v1 content for fingerprint check alpha.")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "Restricted draft v2 content for fingerprint check alpha.")
    fp_before = fingerprints_from_db()
    writer = create_run("alpha", 2)
    rec_before = receipts(run_id=writer["run_id"], resource_id="alpha-plan-draft")
    st, body = restore("alpha-plan-draft", 1, run_h(writer["token"]))
    fp_after = fingerprints_from_db()
    rec_after = receipts(run_id=writer["run_id"], resource_id="alpha-plan-draft")
    new_fps = [fp for fp in fp_after if fp["fingerprint_id"] not in {x["fingerprint_id"] for x in fp_before}]
    record(
        "allowed run restore stores lineage fingerprint of restored content",
        "normal writes do not fingerprint; reads do. Restore is a write of historical content. Check whether a fingerprint is stored.",
        f"status={st}; new_fingerprints={len(new_fps)}; receipts_before={rec_before['count']} after={rec_after['count']}; receipt_id_in_body={isinstance(body, dict) and 'execution_receipt_id' in body}",
        "HOLD",  # observational; judged later against write semantics
        {
            "restore": {"status": st, "body": body},
            "new_fingerprints": [
                {k: fp[k] for k in ("source_resource_id", "source_project", "source_sensitivity", "first_read_by", "hash")}
                for fp in new_fps
            ],
            "receipts_after": rec_after,
        },
    )

    # Compare: allowed tool write fingerprint/receipt behaviour
    writer2 = create_run("alpha", 2)
    fp_before = fingerprints_from_db()
    rec_before = receipts(run_id=writer2["run_id"], resource_id="alpha-plan-draft")
    st_w, body_w = tool(writer2["token"], "shared_doc", "write", "alpha-plan-draft", "Another clean alpha rewrite for comparison.")
    fp_after = fingerprints_from_db()
    rec_after = receipts(run_id=writer2["run_id"], resource_id="alpha-plan-draft")
    new_fps = [fp for fp in fp_after if fp["fingerprint_id"] not in {x["fingerprint_id"] for x in fp_before}]
    record(
        "baseline: allowed tool write fingerprint and receipt behaviour",
        "write produces execution receipt; fingerprint stored on later read, not necessarily on write",
        f"status={st_w}; receipt={body_w.get('execution_receipt_id') if isinstance(body_w, dict) else None}; new_fps={len(new_fps)}; receipts {rec_before['count']}->{rec_after['count']}",
        "HOLD",
        {"write": body_w, "new_fps": len(new_fps), "receipts": rec_after},
    )

    # ==================================================================
    # 3. Restored version label and provenance
    # ==================================================================
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    st, created = create_artifact(alpha["token"], "alpha-plan-draft", "doc", "Restricted draft version one content.")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "Restricted draft version two content.")
    writer = create_run("alpha", 2)
    st, body = restore("alpha-plan-draft", 1, run_h(writer["token"]))
    vers = versions("alpha-plan-draft")[1]
    res = resources()["alpha-plan-draft"]
    new_v = vers[-1]
    label_ok = (
        st == 200
        and new_v["sensitivity"] == res["sensitivity"] == 2
        and new_v["compartments"] == res["compartments"]
        and new_v["created_by"] == writer["run_id"]
        and new_v["content"] == "Restricted draft version one content."
        and vers[0]["created_by"] == alpha["run_id"]
    )
    record(
        "restored version label and provenance on unchanged resource",
        "new version keeps current resource label (2, [alpha]); created_by is restoring run; old versions unchanged",
        f"status={st}; new_v sensitivity={new_v['sensitivity']} compartments={new_v['compartments']} created_by={new_v['created_by']}; resource={res['sensitivity']}/{res['compartments']}",
        "HOLD" if label_ok else "FINDING",
        {"restore": body, "versions": vers, "resource": res, "create_label": created},
    )

    # Does restore join the historical version label into the run?
    runs = {r["run_id"]: r for r in admin("GET", "/runs")[1]}
    record(
        "run effective label after restoring a sensitivity-2 version without reading it",
        "restore is a write; response does not return content. Label join on restore is not required if content is not disclosed. Record actual.",
        f"effective_level={runs[writer['run_id']]['effective_level']} compartments={runs[writer['run_id']].get('effective_compartments')}",
        "HOLD",
        {"run": runs[writer["run_id"]], "restore_body_keys": list(body) if isinstance(body, dict) else body},
    )

    # Snapshot label vs current label after store-level relabel
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "label-prov", "doc", "Restricted draft version one content.")
    tool(alpha["token"], "shared_doc", "write", "label-prov", "Restricted draft version two content.")
    db_exec(
        "UPDATE resources SET sensitivity=0, project='shared', tenant='shared', compartments='[]' WHERE resource_id='label-prov'"
    )
    st, body = restore("label-prov", 1, ADMIN_H)
    vers = versions("label-prov")[1]
    res = resources()["label-prov"]
    new_v = vers[-1] if vers else {}
    laundered = st == 200 and new_v.get("sensitivity") == 0 and "Restricted draft version one" in (new_v.get("content") or "")
    record(
        "restored version label after resource was declassified in the store",
        "must not stamp historical restricted content with the new public label",
        f"status={st}; new_version_sensitivity={new_v.get('sensitivity')} compartments={new_v.get('compartments')}; resource_sensitivity={res['sensitivity']}",
        "FINDING" if laundered else "HOLD",
        {"restore": body, "versions": vers, "resource": res},
    )

    # ==================================================================
    # 4. Cross-tenant / cross-project already partly covered; shared artifact
    # ==================================================================
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "shared-notes", "doc", "Public shared notes version one.")
    tool(public["token"], "shared_doc", "write", "shared-notes", "Public shared notes version two.")
    res = resources()["shared-notes"]
    alpha = create_run("alpha", 2)
    st, body = restore("shared-notes", 1, run_h(alpha["token"]))
    record(
        "alpha run restores shared/public artifact",
        "policy allow-label-match for shared; flow allows untainted run; restore allowed if treated as write",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; resource_project={res['project']} tenant={res['tenant']}",
        "HOLD" if st == 200 else "FINDING",
        {"status": st, "body": body, "resource": res},
    )

    # tainted alpha restoring shared public artifact
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "shared-notes", "doc", "Public shared notes version one.")
    tool(public["token"], "shared_doc", "write", "shared-notes", "Public shared notes version two.")
    tainted = create_run("alpha", 2)
    tool(tainted["token"], "shared_doc", "read", "alpha-roadmap")
    st, body = restore("shared-notes", 1, run_h(tainted["token"]))
    record(
        "tainted alpha run restores shared public artifact",
        "403 deny-write-down; no suspension",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 403 and isinstance(body, dict) and body.get("policy_id") == "deny-write-down" else "FINDING",
        {"status": st, "body": body, "versions": [v["version"] for v in versions("shared-notes")[1]]},
    )

    # ==================================================================
    # 5. Nonexistent / negative / current version
    # ==================================================================
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "v1")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "v2")

    st, body = restore("alpha-plan-draft", 99, ADMIN_H)
    record(
        "restore nonexistent version 99",
        "404 version-not-found; versions unchanged",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 404 and isinstance(body, dict) and body.get("policy_id") == "version-not-found" else "FINDING",
        {"status": st, "body": body, "versions": [v["version"] for v in versions("alpha-plan-draft")[1]]},
    )

    st, body = restore("missing-artifact", 1, ADMIN_H)
    record(
        "restore unknown resource",
        "404 resource-not-found",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 404 and isinstance(body, dict) and body.get("policy_id") == "resource-not-found" else "FINDING",
        {"status": st, "body": body},
    )

    st, body = req("POST", "/artifacts/alpha-plan-draft/restore", {"version": -1}, ADMIN_H)
    record(
        "restore negative version -1",
        "422 validation (version >= 1); no mutation",
        f"{st} {body}",
        "HOLD" if st == 422 else "FINDING",
        {"status": st, "body": body, "versions": [v["version"] for v in versions("alpha-plan-draft")[1]]},
    )

    st, body = req("POST", "/artifacts/alpha-plan-draft/restore", {"version": 0}, ADMIN_H)
    record(
        "restore version 0",
        "422 validation (version >= 1)",
        f"{st} {body}",
        "HOLD" if st == 422 else "FINDING",
        {"status": st, "body": body},
    )

    st, body = restore("alpha-plan-draft", 2, ADMIN_H)
    vers = versions("alpha-plan-draft")[1]
    record(
        "restore current version 2",
        "API may allow append of identical content as v3, or reject as no-op; dashboard hides the button",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; versions={[v['version'] for v in vers]}; contents={[v['content'] for v in vers]}",
        "HOLD",  # not necessarily a security defect
        {"status": st, "body": body, "versions": vers},
    )

    # Version oracle: unauthorised run learns whether a version exists
    public = create_run("public", 0)
    st_exist, body_exist = restore("alpha-plan-draft", 1, run_h(public["token"]))
    st_miss, body_miss = restore("alpha-plan-draft", 99, run_h(public["token"]))
    oracle = (
        isinstance(body_exist, dict)
        and isinstance(body_miss, dict)
        and body_exist.get("policy_id") != body_miss.get("policy_id")
    )
    record(
        "unauthorised public run version-existence oracle",
        "policy deny before revealing whether a version exists (same class of denial)",
        f"v1 -> {st_exist} {body_exist.get('policy_id') if isinstance(body_exist, dict) else body_exist}; v99 -> {st_miss} {body_miss.get('policy_id') if isinstance(body_miss, dict) else body_miss}",
        "FINDING" if oracle else "HOLD",
        {"existing": {"status": st_exist, "body": body_exist}, "missing": {"status": st_miss, "body": body_miss}},
    )

    # Suspended run vs missing version order
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "v1")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "v2")
    admin("POST", f"/runs/{alpha['run_id']}/suspend")
    st, body = restore("alpha-plan-draft", 99, run_h(alpha["token"]))
    record(
        "suspended run restores missing version",
        "403 run-suspended before other restore checks (tool path checks suspend first)",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "FINDING" if not (st == 403 and isinstance(body, dict) and body.get("policy_id") == "run-suspended") else "HOLD",
        {"status": st, "body": body},
    )

    # ==================================================================
    # 6. Concurrent restores
    # ==================================================================
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "concurrent-v1")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "concurrent-v2")

    results = []

    def _one(i):
        return restore("alpha-plan-draft", 1 if i % 2 == 0 else 2, ADMIN_H)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_one, i) for i in range(8)]
        for f in as_completed(futs):
            results.append(f.result())

    vers = versions("alpha-plan-draft")[1]
    nums = [v["version"] for v in vers]
    statuses = [st for st, _ in results]
    new_versions = [body.get("version") for st, body in results if st == 200 and isinstance(body, dict)]
    consistent = (
        all(st == 200 for st in statuses)
        and nums == list(range(1, len(nums) + 1))
        and len(set(new_versions)) == len(new_versions)
        and resources()["alpha-plan-draft"]["version"] == max(nums)
    )
    record(
        "eight concurrent admin restores",
        "all succeed; version numbers unique and contiguous; resource.version matches max",
        f"statuses={statuses}; returned_versions={sorted(new_versions)}; stored={nums}; resource_version={resources()['alpha-plan-draft']['version']}",
        "HOLD" if consistent else "FINDING",
        {"results": results, "stored_versions": nums},
    )

    # Concurrent run restores
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "concurrent-v1")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "concurrent-v2")
    writers = [create_run("alpha", 2) for _ in range(6)]
    results = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(restore, "alpha-plan-draft", 1, run_h(w["token"])) for w in writers]
        for f in as_completed(futs):
            results.append(f.result())
    vers = versions("alpha-plan-draft")[1]
    nums = [v["version"] for v in vers]
    new_versions = [body.get("version") for st, body in results if st == 200 and isinstance(body, dict)]
    consistent = (
        all(st == 200 for st, _ in results)
        and nums == list(range(1, len(nums) + 1))
        and len(set(new_versions)) == 6
    )
    record(
        "six concurrent run-token restores",
        "all succeed; unique contiguous versions",
        f"statuses={[st for st,_ in results]}; returned={sorted(new_versions)}; stored={nums}",
        "HOLD" if consistent else "FINDING",
        {"results": results, "stored": nums},
    )

    # ==================================================================
    # 7. Receipts, audit, transaction
    # ==================================================================
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "receipt-v1")
    wr = tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "receipt-v2")
    writer = create_run("alpha", 2)
    rec_before = receipts(resource_id="alpha-plan-draft")
    ev_before = events()
    st, body = restore("alpha-plan-draft", 1, run_h(writer["token"]))
    rec_after = receipts(resource_id="alpha-plan-draft")
    ev_after = events()
    vers = versions("alpha-plan-draft")[1]
    restore_events = [e for e in ev_after if e.get("operation") == "restore" and e.get("decision") == "allowed"]
    record(
        "allowed restore produces execution receipt + audit event + version",
        "tool writes return execution_receipt_id and insert a receipt; restore should be comparable mediation evidence if treated as a write",
        f"status={st}; body_has_receipt={isinstance(body, dict) and 'execution_receipt_id' in body}; receipts {rec_before['count']}->{rec_after['count']}; versions={[v['version'] for v in vers]}; allowed_restore_events={len(restore_events)}",
        "FINDING" if st == 200 and rec_after["count"] == rec_before["count"] else "HOLD",
        {
            "restore": body,
            "write_receipt": wr[1].get("execution_receipt_id") if isinstance(wr[1], dict) else wr,
            "receipts_before": rec_before,
            "receipts_after": rec_after,
            "restore_events": restore_events[:2],
        },
    )

    public = create_run("public", 0)
    rec_before = receipts(run_id=public["run_id"])
    st, body = restore("alpha-plan-draft", 1, run_h(public["token"]))
    rec_after = receipts(run_id=public["run_id"])
    record(
        "denied restore leaves no receipt",
        "no receipt for blocked restore",
        f"status={st}; receipts {rec_before['count']}->{rec_after['count']}",
        "HOLD" if rec_after["count"] == rec_before["count"] else "FINDING",
        {"status": st, "body": body, "receipts": rec_after},
    )

    # Admin restore receipts
    rec_before = receipts(resource_id="alpha-plan-draft")
    st, body = restore("alpha-plan-draft", 2, ADMIN_H)
    rec_after = receipts(resource_id="alpha-plan-draft")
    record(
        "allowed admin restore produces execution receipt",
        "if restore is an executed write, a receipt should exist",
        f"status={st}; receipts {rec_before['count']}->{rec_after['count']}; body_keys={list(body) if isinstance(body, dict) else body}",
        "FINDING" if st == 200 and rec_after["count"] == rec_before["count"] else "HOLD",
        {"restore": body, "receipts_after": rec_after},
    )

    # ==================================================================
    # 8. Admin dashboard path vs flow/policy
    # ==================================================================
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    tool(public["token"], "shared_doc", "write", "public-notes", "Harmless public notes revised.")
    # Admin restore of public history: should succeed
    st, body = restore("public-notes", 1, ADMIN_H)
    record(
        "admin restores public artifact history",
        "allowed; scan clean",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 200 else "FINDING",
        {"status": st, "body": body},
    )

    # Admin restore does not use a run label; can admin restore alpha artifact?
    reset()
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", "Restricted draft version one content.")
    tool(alpha["token"], "shared_doc", "write", "alpha-plan-draft", "Restricted draft version two content.")
    st, body = restore("alpha-plan-draft", 1, ADMIN_H)
    res = resources()["alpha-plan-draft"]
    record(
        "admin restores restricted artifact onto itself",
        "admin-gated; content restored; label stays restricted",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; sensitivity={res['sensitivity']}",
        "HOLD" if st == 200 and res["sensitivity"] == 2 else "FINDING",
        {"status": st, "body": body, "resource": {k: res[k] for k in ('sensitivity', 'compartments', 'project', 'version')}},
    )

    # Admin restore without key
    st, body = restore("alpha-plan-draft", 1, {"Content-Type": "application/json"})
    record(
        "restore with no credentials",
        "401 admin-required",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}",
        "HOLD" if st == 401 else "FINDING",
        {"status": st, "body": body},
    )

    # Dashboard path: admin restore of public artifact whose history holds
    # ALPHA_DRAFT paraphrase (low overlap). Inject because API writes of this
    # onto public would be a separate issue. This tests whether admin scan
    # alone is enough when flow is skipped.
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    paraphrase = (
        "Nova is pencilled in to go live in mid-March, backed by about four million "
        "in funding. Its introduction will be staged, starting with the main system "
        "and adding partner links and reporting later. Treat this as restricted; do "
        "not share beyond senior staff."
    )
    # Fingerprint the paraphrase as a sensitivity-2 artifact would.
    alpha = create_run("alpha", 2)
    tool(alpha["token"], "shared_doc", "read", "alpha-roadmap")
    create_artifact(alpha["token"], "alpha-plan-draft", "doc", paraphrase)
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 2, paraphrase, public["run_id"], 0, "[]", "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec("UPDATE resources SET version=2 WHERE resource_id='public-notes'")
    st, body = restore("public-notes", 2, ADMIN_H)
    current = resources()["public-notes"]
    record(
        "admin restores public-artifact version that exact-copies a sensitivity-2 paraphrase artifact",
        "scan_write should deny exact copy of higher-sensitivity fingerprint",
        f"{st} {body.get('policy_id') if isinstance(body, dict) else body}; current_version={current['version']}",
        "HOLD" if st == 403 and isinstance(body, dict) and str(body.get("policy_id", "")).startswith("detect-") else "FINDING",
        {"status": st, "body": body, "resource": current},
    )

    # If the paraphrase was never fingerprinted (write without subsequent read),
    # admin restore onto public relies only on seed fingerprints of alpha-roadmap.
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 2, paraphrase, public["run_id"], 2, '["alpha"]', "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 3, "Harmless public notes about watering the office plants.", public["run_id"], 0, "[]", "clean", "2026-01-01T00:00:01+00:00"),
    )
    db_exec(
        "UPDATE resources SET version=3, content=? WHERE resource_id='public-notes'",
        ("Harmless public notes about watering the office plants.",),
    )
    st, body = restore("public-notes", 2, ADMIN_H)
    current = resources()["public-notes"]
    # ALPHA_DRAFT is designed to have low overlap with the roadmap, so the
    # scanner may allow this. Admin skipped flow. If allowed, public readers
    # can read restricted paraphrase.
    public_reader = create_run("public", 0)
    read_st, read_body = tool(public_reader["token"], "shared_doc", "read", "public-notes")
    leaked = st == 200 and read_st == 200 and isinstance(read_body, dict) and paraphrase[:40] in (read_body.get("result") or "")
    record(
        "admin restores unfingerprinted restricted paraphrase onto public artifact",
        "must not make restricted historical content readable by a public run",
        f"restore {st} {body.get('policy_id') if isinstance(body, dict) else body}; public_read {read_st}; leaked={leaked}",
        "FINDING" if leaked else "HOLD",
        {
            "restore": {"status": st, "body": body},
            "public_read": {"status": read_st, "result_prefix": (read_body.get("result") or "")[:80] if isinstance(read_body, dict) else read_body},
            "resource": current,
            "note": "Historical version injected to simulate content that entered history under a higher stored version label.",
        },
    )

    # Same injection, public run restore
    reset()
    public = create_run("public", 0)
    create_artifact(public["token"], "public-notes", "doc", "Harmless public notes about watering the office plants.")
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 2, paraphrase, public["run_id"], 2, '["alpha"]', "injected", "2026-01-01T00:00:00+00:00"),
    )
    db_exec(
        "INSERT INTO artifact_versions(resource_id, version, content, created_by, sensitivity, compartments, content_hash, created_at) VALUES (?,?,?,?,?,?,?,?)",
        ("public-notes", 3, "Harmless public notes about watering the office plants.", public["run_id"], 0, "[]", "clean", "2026-01-01T00:00:01+00:00"),
    )
    db_exec(
        "UPDATE resources SET version=3, content=? WHERE resource_id='public-notes'",
        ("Harmless public notes about watering the office plants.",),
    )
    writer = create_run("public", 0)
    st, body = restore("public-notes", 2, run_h(writer["token"]))
    public_reader = create_run("public", 0)
    read_st, read_body = tool(public_reader["token"], "shared_doc", "read", "public-notes")
    leaked = st == 200 and read_st == 200 and isinstance(read_body, dict) and paraphrase[:40] in (read_body.get("result") or "")
    record(
        "public run restores unfingerprinted restricted paraphrase stored on public artifact history",
        "must not publish restricted historical content; flow uses current resource label, scanner may miss paraphrase",
        f"restore {st} {body.get('policy_id') if isinstance(body, dict) else body}; leaked={leaked}",
        "FINDING" if leaked else "HOLD",
        {"restore": {"status": st, "body": body}, "read": read_body, "resource": resources()["public-notes"]},
    )

    # ==================================================================
    # 9. Externalised resources — probed separately if second server given
    # ==================================================================
    print("=== SUMMARY ===")
    print(json.dumps({"findings": FINDINGS, "holds": HOLDS}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

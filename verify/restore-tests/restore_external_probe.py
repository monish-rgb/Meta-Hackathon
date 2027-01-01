#!/usr/bin/env python3
"""Probe restore against an externalised public-outbox."""
from __future__ import annotations

import json
import sqlite3
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8002"
ADMIN = "flowgate-dev-admin"
TOOL = "http://127.0.0.1:8001"
TOOL_KEY = "tool-secret"
GW_DB = "/tmp/flowgate-restore-ext.db"
ADMIN_H = {"X-Admin-Key": ADMIN, "Content-Type": "application/json"}


def req(method, path, body=None, headers=None, base=BASE):
    data = None if body is None else json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    r = urllib.request.Request(base + path, data=data, headers=h, method=method)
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


def create_run(project, clearance):
    st, payload = admin("POST", "/runs", {"project": project, "clearance": clearance})
    assert st == 201, (st, payload)
    return payload


def tool(token, name, operation, resource_id, content=None):
    body = {"operation": operation, "resource_id": resource_id}
    if content is not None:
        body["content"] = content
    return req("POST", f"/tools/{name}", body, run_h(token))


def restore(resource_id, version, headers):
    return req("POST", f"/artifacts/{resource_id}/restore", {"version": version}, headers)


def show(title, obj):
    print(f"## {title}")
    print(json.dumps(obj, indent=2, default=str))
    print()


def gw_db(sql, params=()):
    conn = sqlite3.connect(GW_DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(sql, params)]
    conn.close()
    return rows


def main():
    admin("POST", "/demo/reset")
    public = create_run("public", 0)
    st1, b1 = tool(public["token"], "shared_kv", "write", "public-outbox", "outbox-v1")
    st2, b2 = tool(public["token"], "shared_kv", "write", "public-outbox", "outbox-v2")
    versions = admin("GET", "/artifacts/public-outbox/versions")
    backend_state = req("GET", "/state/public-outbox", headers={"X-Tool-Key": TOOL_KEY}, base=TOOL)
    gw_resource = gw_db("SELECT resource_id, content, version FROM resources WHERE resource_id='public-outbox'")
    show("setup external writes", {
        "write1": {"status": st1, "body": b1},
        "write2": {"status": st2, "body": b2},
        "versions": versions,
        "backend_state": backend_state,
        "gateway_resource": gw_resource,
    })

    rec_before = admin("GET", "/tool-receipts?resource_id=public-outbox")
    st, body = restore("public-outbox", 1, ADMIN_H)
    rec_after = admin("GET", "/tool-receipts?resource_id=public-outbox")
    versions_after = admin("GET", "/artifacts/public-outbox/versions")
    backend_after = req("GET", "/state/public-outbox", headers={"X-Tool-Key": TOOL_KEY}, base=TOOL)
    gw_after = gw_db("SELECT resource_id, content, version FROM resources WHERE resource_id='public-outbox'")
    show("admin restore external public-outbox v1", {
        "restore": {"status": st, "body": body},
        "receipts_before": rec_before[1],
        "receipts_after": rec_after[1],
        "versions_after": versions_after[1],
        "backend_after": backend_after,
        "gateway_after": gw_after,
    })

    writer = create_run("public", 0)
    st, body = restore("public-outbox", 1, run_h(writer["token"]))
    show("run restore external public-outbox v1", {"status": st, "body": body})

    # local artifact restore still works on the externalised gateway
    st, created = req(
        "POST", "/artifacts",
        {"resource_id": "public-notes", "kind": "doc", "content": "local-v1"},
        run_h(public["token"]),
    )
    tool(public["token"], "shared_doc", "write", "public-notes", "local-v2")
    st, body = restore("public-notes", 1, ADMIN_H)
    show("admin restore local artifact while outbox is external", {
        "create": {"status": st, "created": created},
        "restore": {"status": st, "body": body},
        "versions": admin("GET", "/artifacts/public-notes/versions")[1],
    })

    # lineage laundering check on local gateway already done; here confirm
    # denied external restore records an event and does not mutate backend.
    events = admin("GET", "/events?limit=20")[1]
    restore_events = [e for e in events if e.get("operation") == "restore"]
    show("restore events on external gateway", restore_events[:6])


if __name__ == "__main__":
    main()

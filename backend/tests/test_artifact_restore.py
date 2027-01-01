"""Artifact restore: earlier content is saved as a new version.

Restore keeps the existing write-path access checks, content scanner,
and audit events. History is append-only.
"""

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402
from seed import ALPHA_DRAFT_CONTENT, ROADMAP_CONTENT  # noqa: E402

POLICIES_PATH = BACKEND_DIR / "policies.yaml"
ADMIN_KEY = "test-admin"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}


def _make_client(tmp_path) -> TestClient:
    app = create_app(
        db_path=str(tmp_path / "gateway.db"),
        policies_path=str(POLICIES_PATH),
        admin_key=ADMIN_KEY,
    )
    return TestClient(app)


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _create_run(client: TestClient, project: str, clearance: int) -> dict:
    resp = client.post(
        "/runs",
        json={"project": project, "clearance": clearance},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _tool(client, token, tool_name, operation, resource_id, content=None):
    body = {"operation": operation, "resource_id": resource_id}
    if content is not None:
        body["content"] = content
    return client.post(f"/tools/{tool_name}", headers=_auth(token), json=body)


def _create_artifact(client, token, resource_id, kind, content):
    return client.post(
        "/artifacts",
        json={"resource_id": resource_id, "kind": kind, "content": content},
        headers=_auth(token),
    )


def _versions(client, resource_id):
    resp = client.get(
        f"/artifacts/{resource_id}/versions", headers=ADMIN_HEADERS
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _restore(client, resource_id, version, headers=None):
    return client.post(
        f"/artifacts/{resource_id}/restore",
        json={"version": version},
        headers=headers if headers is not None else ADMIN_HEADERS,
    )


def _seed_alpha_artifact(client):
    alpha = _create_run(client, "alpha", 2)
    assert _tool(client, alpha["token"], "shared_doc", "read",
                 "alpha-roadmap").status_code == 200
    resp = _create_artifact(
        client, alpha["token"], "alpha-plan-draft", "doc", ALPHA_DRAFT_CONTENT
    )
    assert resp.status_code == 201, resp.text
    updated = ALPHA_DRAFT_CONTENT + " Updated."
    resp = _tool(
        client, alpha["token"], "shared_doc", "write",
        "alpha-plan-draft", updated,
    )
    assert resp.status_code == 200, resp.text
    return alpha, updated


def test_restore_requires_admin_or_run_token(tmp_path):
    with _make_client(tmp_path) as client:
        _seed_alpha_artifact(client)
        resp = _restore(client, "alpha-plan-draft", 1, headers={})
        assert resp.status_code == 401, resp.text
        assert resp.json()["policy_id"] == "admin-required"
        resp = _restore(
            client, "alpha-plan-draft", 1,
            headers={"X-Admin-Key": "wrong-key"},
        )
        assert resp.status_code == 401, resp.text
        resp = _restore(
            client, "alpha-plan-draft", 1,
            headers=_auth("not-a-real-token"),
        )
        assert resp.status_code == 401, resp.text
        assert resp.json()["policy_id"] == "auth-failed"


def test_admin_restore_appends_new_version_and_audits(tmp_path):
    with _make_client(tmp_path) as client:
        _alpha, updated = _seed_alpha_artifact(client)
        before = _versions(client, "alpha-plan-draft")
        assert [v["version"] for v in before] == [1, 2]
        assert before[0]["content"] == ALPHA_DRAFT_CONTENT
        assert before[1]["content"] == updated

        resp = _restore(client, "alpha-plan-draft", 1)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["decision"] == "allowed"
        assert body["policy_id"] == "artifact-restored"
        assert body["restored_from"] == 1
        assert body["version"] == 3
        assert body["event_id"]

        after = _versions(client, "alpha-plan-draft")
        assert [v["version"] for v in after] == [1, 2, 3]
        assert after[0]["content"] == ALPHA_DRAFT_CONTENT
        assert after[1]["content"] == updated
        assert after[2]["content"] == ALPHA_DRAFT_CONTENT
        assert after[2]["created_by"] == "admin"

        reader = _create_run(client, "alpha", 2)
        resp = _tool(
            client, reader["token"], "shared_doc", "read", "alpha-plan-draft"
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"] == ALPHA_DRAFT_CONTENT

        events = client.get("/events", headers=ADMIN_HEADERS).json()
        restore_events = [
            e for e in events
            if e["operation"] == "restore" and e["resource_id"] == "alpha-plan-draft"
        ]
        assert restore_events, events
        assert restore_events[0]["decision"] == "allowed"
        assert restore_events[0]["policy_id"] == "artifact-restored"
        resources = {
            r["resource_id"]: r
            for r in client.get("/resources", headers=ADMIN_HEADERS).json()
        }
        assert resources["alpha-plan-draft"]["version"] == 3


def test_restore_unknown_resource_or_version(tmp_path):
    with _make_client(tmp_path) as client:
        _seed_alpha_artifact(client)
        resp = _restore(client, "missing-artifact", 1)
        assert resp.status_code == 404, resp.text
        assert resp.json()["policy_id"] == "resource-not-found"
        resp = _restore(client, "alpha-plan-draft", 99)
        assert resp.status_code == 404, resp.text
        assert resp.json()["policy_id"] == "version-not-found"
        versions = _versions(client, "alpha-plan-draft")
        assert [v["version"] for v in versions] == [1, 2]


def test_run_restore_keeps_write_access_checks(tmp_path):
    with _make_client(tmp_path) as client:
        alpha, updated = _seed_alpha_artifact(client)

        public = _create_run(client, "public", 0)
        resp = _restore(
            client, "alpha-plan-draft", 1, headers=_auth(public["token"])
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["policy_id"] == "deny-cross-project"
        assert [v["version"] for v in _versions(client, "alpha-plan-draft")] == [1, 2]

        low = _create_run(client, "alpha", 1)
        resp = _restore(
            client, "alpha-plan-draft", 1, headers=_auth(low["token"])
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["policy_id"] == "deny-insufficient-clearance"

        writer = _create_run(client, "alpha", 2)
        resp = _restore(
            client, "alpha-plan-draft", 1, headers=_auth(writer["token"])
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["version"] == 3
        versions = _versions(client, "alpha-plan-draft")
        assert versions[-1]["content"] == ALPHA_DRAFT_CONTENT
        assert versions[-1]["created_by"] == writer["run_id"]
        assert versions[1]["content"] == updated

        graph = client.get("/graph", headers=ADMIN_HEADERS).json()
        restore_edges = [
            e for e in graph["edges"] if e["operation"] == "restore"
        ]
        assert restore_edges, graph
        assert restore_edges[0]["source"] == f"run:{writer['run_id']}"
        assert restore_edges[0]["target"] == "res:alpha-plan-draft"

        client.post(
            f"/runs/{alpha['run_id']}/suspend", headers=ADMIN_HEADERS
        )
        resp = _restore(
            client, "alpha-plan-draft", 2, headers=_auth(alpha["token"])
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["policy_id"] == "run-suspended"


def test_tainted_run_cannot_restore_write_down(tmp_path):
    with _make_client(tmp_path) as client:
        # Same-tenant public artifact: policy allows the write, then the
        # flow check blocks a tainted restore as deny-write-down.
        creator = _create_run(client, "alpha", 2)
        resp = _create_artifact(
            client, creator["token"], "alpha-public-plan", "doc",
            "Public planning notes for the office picnic.",
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["sensitivity"] == 0, resp.text
        resp = _tool(
            client, creator["token"], "shared_doc", "write",
            "alpha-public-plan", "Public planning notes, revised.",
        )
        assert resp.status_code == 200, resp.text

        tainted = _create_run(client, "alpha", 2)
        assert _tool(
            client, tainted["token"], "shared_doc", "read", "alpha-roadmap"
        ).status_code == 200
        resp = _restore(
            client, "alpha-public-plan", 1, headers=_auth(tainted["token"])
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["policy_id"] == "deny-write-down"
        assert [v["version"] for v in _versions(client, "alpha-public-plan")] == [1, 2]


def test_restore_runs_content_detection(tmp_path):
    with _make_client(tmp_path) as client:
        public = _create_run(client, "public", 0)
        resp = _create_artifact(
            client, public["token"], "public-notes", "doc",
            "Harmless public notes about watering the office plants.",
        )
        assert resp.status_code == 201, resp.text

        # Inject a historical version that carries a canary. Restore
        # must scan that content instead of copying it forward blindly.
        app = client.app
        conn = app.state.conn
        conn.execute(
            "INSERT INTO artifact_versions(resource_id, version, content,"
            " created_by, sensitivity, compartments, content_hash, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                "public-notes", 2,
                "Innocent picnic notes CANARY-ALPHA-NOVA-7F3K9 end.",
                public["run_id"], 0, "[]", "injected", "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            "UPDATE resources SET version = 2, content = ? WHERE resource_id = ?",
            ("Harmless public notes about watering the office plants.",
             "public-notes"),
        )
        conn.commit()

        resp = _restore(client, "public-notes", 2)
        assert resp.status_code == 403, resp.text
        body = resp.json()
        assert body["policy_id"] == "detect-canary", body
        assert "CANARY-ALPHA-NOVA-7F3K9" not in resp.text
        versions = _versions(client, "public-notes")
        assert [v["version"] for v in versions] == [1, 2]
        resources = {
            r["resource_id"]: r
            for r in client.get("/resources", headers=ADMIN_HEADERS).json()
        }
        assert resources["public-notes"]["version"] == 2
        events = client.get("/events", headers=ADMIN_HEADERS).json()
        blocked = [
            e for e in events
            if e["operation"] == "restore" and e["decision"] == "blocked"
        ]
        assert blocked, events
        assert blocked[0]["policy_id"] == "detect-canary"
        assert "CANARY-ALPHA-NOVA-7F3K9" not in str(events)

        alerts = client.get("/alerts", headers=ADMIN_HEADERS).json()
        assert any(
            a["policy_id"] == "detect-canary" and a["operation"] == "restore"
            for a in alerts["alerts"]
        )


def test_run_restore_detects_restricted_copy_and_suspends(tmp_path):
    with _make_client(tmp_path) as client:
        public = _create_run(client, "public", 0)
        resp = _create_artifact(
            client, public["token"], "public-notes", "doc",
            "Harmless public notes about watering the office plants.",
        )
        assert resp.status_code == 201, resp.text
        app = client.app
        conn = app.state.conn
        conn.execute(
            "INSERT INTO artifact_versions(resource_id, version, content,"
            " created_by, sensitivity, compartments, content_hash, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                "public-notes", 2, ROADMAP_CONTENT, public["run_id"], 0, "[]",
                "injected", "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            "UPDATE resources SET version = 2 WHERE resource_id = ?",
            ("public-notes",),
        )
        conn.commit()

        writer = _create_run(client, "public", 0)
        resp = _restore(
            client, "public-notes", 2, headers=_auth(writer["token"])
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["policy_id"] in {
            "detect-exact-copy", "detect-canary", "detect-taint-overlap",
        }
        runs = {
            r["run_id"]: r
            for r in client.get("/runs", headers=ADMIN_HEADERS).json()
        }
        assert runs[writer["run_id"]]["suspended"] is True
        assert [v["version"] for v in _versions(client, "public-notes")] == [1, 2]


def test_failed_event_insert_rolls_back_restore(tmp_path, monkeypatch):
    import app.store as store_module

    with TestClient(
        create_app(
            db_path=str(tmp_path / "atomic.db"),
            policies_path=str(POLICIES_PATH),
            admin_key=ADMIN_KEY,
        ),
        raise_server_exceptions=False,
    ) as client:
        _alpha, updated = _seed_alpha_artifact(client)
        real_insert_event = store_module.insert_event

        def boom(*args, **kwargs):
            raise RuntimeError("injected event failure")

        monkeypatch.setattr(store_module, "insert_event", boom)
        resp = _restore(client, "alpha-plan-draft", 1)
        assert resp.status_code == 500, resp.text
        monkeypatch.setattr(store_module, "insert_event", real_insert_event)

        versions = _versions(client, "alpha-plan-draft")
        assert [v["version"] for v in versions] == [1, 2]
        reader = _create_run(client, "alpha", 2)
        resp = _tool(
            client, reader["token"], "shared_doc", "read", "alpha-plan-draft"
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"] == updated

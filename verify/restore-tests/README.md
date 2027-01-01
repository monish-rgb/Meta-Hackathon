# Restore adversarial probes

Live HTTP probes used to review `POST /artifacts/{resource_id}/restore`.
They do not change gateway code.

Start the backend in demo mode, then from the repo root:

```bash
python3 verify/restore-tests/restore_adversarial_probe.py http://127.0.0.1:8000 flowgate-dev-admin backend/gateway.db
python3 verify/restore-tests/restore_followup_probe.py http://127.0.0.1:8000 flowgate-dev-admin backend/gateway.db
```

Externalised-resource probe (gateway on 8002, tool backend on 8001):

```bash
python3 verify/restore-tests/restore_external_probe.py
```

The follow-up probe writes resource labels directly in SQLite because FlowGate has no declassification API. That step is required to test restore of a version written before a later label change.

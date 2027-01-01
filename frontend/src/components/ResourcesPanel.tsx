import { useEffect, useState } from 'react';
import { listArtifactVersions, restoreArtifactVersion } from '../api';
import type { ArtifactVersion, Resource } from '../api';

interface Props {
  resources: Resource[];
  hasAdminKey: boolean;
  onChanged: () => void;
}

function preview(content: string, limit = 96): string {
  const text = content.replace(/\s+/g, ' ').trim();
  if (text.length <= limit) return text || '(empty)';
  return `${text.slice(0, limit)}…`;
}

export default function ResourcesPanel({ resources, hasAdminKey, onChanged }: Props) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [versions, setVersions] = useState<ArtifactVersion[]>([]);
  const [loadingVersions, setLoadingVersions] = useState(false);
  const [pendingVersion, setPendingVersion] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<string | null>(null);

  const selected = resources.find((r) => r.resource_id === selectedId) ?? null;
  const currentVersion = selected?.version ?? 1;

  useEffect(() => {
    if (!selectedId || !hasAdminKey) {
      setVersions([]);
      return;
    }
    let cancelled = false;
    setLoadingVersions(true);
    setError(null);
    void listArtifactVersions(selectedId)
      .then((rows) => {
        if (!cancelled) setVersions(rows);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setVersions([]);
          setError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingVersions(false);
      });
    return () => {
      cancelled = true;
    };
  }, [selectedId, hasAdminKey, currentVersion]);

  const handleRestore = async (version: number) => {
    if (!selectedId) return;
    setPendingVersion(version);
    setError(null);
    setStatus(null);
    try {
      const result = await restoreArtifactVersion(selectedId, version);
      setStatus(
        `Restored version ${result.restored_from} as new version ${result.version}.`,
      );
      onChanged();
      const rows = await listArtifactVersions(selectedId);
      setVersions(rows);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setPendingVersion(null);
    }
  };

  if (resources.length === 0) {
    return <p className="muted">No resources yet.</p>;
  }

  return (
    <div className="resources-panel">
      <table className="table">
        <thead>
          <tr>
            <th>resource_id</th>
            <th>kind</th>
            <th>project</th>
            <th>tenant</th>
            <th>label</th>
            <th>version</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {resources.map((r: Resource) => (
            <tr
              key={r.resource_id}
              className={selectedId === r.resource_id ? 'selected' : undefined}
            >
              <td>
                <code>{r.resource_id}</code>
              </td>
              <td>{r.kind}</td>
              <td>{r.project}</td>
              <td>{r.tenant ?? r.project}</td>
              <td>
                {r.sensitivity}
                {(r.compartments ?? []).length > 0
                  ? ` / ${(r.compartments ?? []).join(', ')}`
                  : ''}
              </td>
              <td>{r.version ?? 1}</td>
              <td>
                <button
                  className="secondary"
                  onClick={() => {
                    setSelectedId(r.resource_id);
                    setStatus(null);
                    setError(null);
                  }}
                >
                  Versions
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>

      {selected && (
        <div className="version-history">
          <h3>
            Version history — <code>{selected.resource_id}</code>
          </h3>
          <p className="muted">
            Restore copies an earlier version forward as a new version. History
            stays intact, and the restore still runs content detection.
          </p>
          {error && <div className="banner error">{error}</div>}
          {status && <div className="banner">{status}</div>}
          {loadingVersions ? (
            <p className="muted">Loading versions…</p>
          ) : versions.length === 0 ? (
            <p className="muted">
              No stored versions for this resource yet. Seeded fixtures gain
              history after they are created as artifacts or versioned writes.
            </p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th>version</th>
                  <th>created_by</th>
                  <th>created_at</th>
                  <th>preview</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {versions.map((v) => {
                  const isCurrent = v.version === currentVersion;
                  return (
                    <tr key={`${v.resource_id}-${v.version}`}>
                      <td>
                        {v.version}
                        {isCurrent ? ' (current)' : ''}
                      </td>
                      <td>
                        {v.created_by ? <code>{v.created_by}</code> : '—'}
                      </td>
                      <td>{v.created_at}</td>
                      <td className="version-preview">{preview(v.content)}</td>
                      <td>
                        {isCurrent ? (
                          <span className="muted">current</span>
                        ) : (
                          <button
                            disabled={
                              !hasAdminKey || pendingVersion === v.version
                            }
                            onClick={() => void handleRestore(v.version)}
                          >
                            {pendingVersion === v.version
                              ? 'Restoring…'
                              : 'Restore'}
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}

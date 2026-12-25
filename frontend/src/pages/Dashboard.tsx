import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { useState } from 'react'
import { AlertTriangle, Download, HardDrive, Play, Plus, RefreshCw, Video, X } from 'lucide-react'
import { api } from '@/lib/api'
import { getWindowsPackageDownloadUrl } from '@/lib/download'
import { launchOpenSnapProtocol } from '@/lib/protocol'
import { getServiceBaseUrl, isRemoteUiShell, isSameOriginService } from '@/lib/runtime'
import { titleCase } from '@/lib/titleCase'
import { formatBytes, formatDate } from '@/lib/utils'
import { DeleteSessionButton } from '@/components/DeleteSessionButton'
import { LivePreview } from '@/components/LivePreview'
import { Badge, Button, Card, PageHeader, StatusDot } from '@/components/ui'

export function Dashboard() {
  const qc = useQueryClient()
  const health = useQuery({ queryKey: ['health'], queryFn: api.health, refetchInterval: 3000 })
  const sessions = useQuery({ queryKey: ['sessions'], queryFn: () => api.sessions() })
  const [previewOpen, setPreviewOpen] = useState(false)
  const retryCamera = useMutation({
    mutationFn: () => api.reconnectCapture(),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['health'] })
      qc.invalidateQueries({ queryKey: ['devices'] })
    },
  })

  const h = health.data
  const warnings = h?.warnings ?? []
  const serviceBase = getServiceBaseUrl() || window.location.origin
  const downloadUrl = getWindowsPackageDownloadUrl()
  const remoteShell = isRemoteUiShell()

  return (
    <div>
      <PageHeader
        title="Dashboard"
        subtitle={
          isSameOriginService()
            ? 'Recording service status and recent sessions'
            : `UI may be remote; processing is local at ${serviceBase}`
        }
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {remoteShell ? (
              <a href={downloadUrl} rel="noreferrer">
                <Button type="button" size="lg" variant="secondary">
                  <Download className="h-5 w-5" />
                  Download Windows package
                </Button>
              </a>
            ) : null}
            <Link to="/sessions/new">
              <Button size="lg">
                <Plus className="h-5 w-5" />
                New Session
              </Button>
            </Link>
          </div>
        }
      />

      <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4 animate-fade-up">
        <Card className="p-5">
          <div className="text-sm text-[var(--color-muted)]">Recording service</div>
          <div className="mt-2 text-xl font-semibold">{h ? 'Online' : health.isError ? 'Offline' : '…'}</div>
          <div className="mt-3">
            <StatusDot active={!!h && h.status === 'ok'} label={h?.service ?? 'Checking…'} />
          </div>
          <div className="mt-2 text-xs text-[var(--color-muted)]">Build {h?.version ?? '…'}</div>
        </Card>
        <button
          type="button"
          className="cursor-pointer rounded-2xl text-left"
          onClick={() => setPreviewOpen(true)}
          aria-haspopup="dialog"
          aria-expanded={previewOpen}
        >
          <Card className="h-full p-5 transition hover:border-[var(--color-brand)] hover:shadow-md">
            <div className="text-sm text-[var(--color-muted)]">Capture device</div>
            <div className="mt-2 text-xl font-semibold">
              {(h?.cameras_detected ?? 0) > 0
                ? `${h?.cameras_detected} detected`
                : 'None detected'}
            </div>
            <div className="mt-3 text-sm text-[var(--color-muted)]">
              {h?.camera_names?.[0] ||
                (h?.active_session_id
                  ? `${h?.capture.source_type ?? '—'}${h?.capture.incoming_fps ? ` · ${h.capture.incoming_fps.toFixed(1)} in FPS` : ''}`
                  : 'Press to check the live picture')}
            </div>
          </Card>
        </button>
        <Card className="p-5">
          <div className="text-sm text-[var(--color-muted)]">Recording status</div>
          <div className="mt-2 flex items-center gap-2 text-xl font-semibold capitalize">
            {h?.recording_state === 'recording' ? (
              <span className="rec-dot inline-block h-3 w-3 rounded-full bg-red-600" />
            ) : null}
            {h?.recording_state ?? '—'}
          </div>
          <div className="mt-3 text-sm text-[var(--color-muted)]">
            Active session: {h?.active_session_id ?? 'None'}
          </div>
        </Card>
        <Card className="p-5">
          <div className="text-sm text-[var(--color-muted)]">Disk space</div>
          <div className="mt-2 text-xl font-semibold">
            {h ? formatBytes(h.disk_free_bytes) : '—'}
          </div>
          <div className="mt-3 flex items-center gap-2 text-sm text-[var(--color-muted)]">
            <HardDrive className="h-4 w-4" />
            {h ? `${formatBytes(h.disk_free_bytes)} free of ${formatBytes(h.disk_total_bytes)}` : '…'}
          </div>
        </Card>
      </div>

      {health.isError ? (
        <Card className="mt-4 border-red-200 bg-red-50/80 p-4">
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 text-red-700" />
            <div className="space-y-2">
              <div className="font-semibold text-red-900">Local recording service unreachable</div>
              <p className="text-sm text-red-900">
                {remoteShell ? (
                  <>
                    Download <strong>OpenSnap-windows.zip</strong> from this site, extract it, and
                    double-click <strong>OpenSnap.exe</strong>. Prefer the local window at{' '}
                    <a
                      className="font-semibold underline"
                      href="http://127.0.0.1:8000"
                      target="_blank"
                      rel="noreferrer"
                    >
                      http://127.0.0.1:8000
                    </a>
                    . This Cloudflare page cannot capture video by itself — PHI stays on the PC.
                  </>
                ) : (
                  <>
                    Run <strong>OpenSnap.exe</strong> on the Windows PC (double-click). It starts the
                    recorder and opens the app at{' '}
                    <a
                      className="font-semibold underline"
                      href="http://127.0.0.1:8000"
                      target="_blank"
                      rel="noreferrer"
                    >
                      http://127.0.0.1:8000
                    </a>
                    .
                  </>
                )}
              </p>
              <div className="flex flex-wrap items-center gap-3 text-sm">
                {remoteShell ? (
                  <>
                    <a href={downloadUrl} rel="noreferrer">
                      <Button type="button" size="sm">
                        <Download className="h-4 w-4" />
                        Download Windows package
                      </Button>
                    </a>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        launchOpenSnapProtocol()
                        window.setTimeout(() => void health.refetch(), 2500)
                      }}
                    >
                      <Play className="h-4 w-4" />
                      Try opensnap:// (optional)
                    </Button>
                  </>
                ) : null}
                <a className="font-semibold underline text-red-950" href={`${serviceBase}/api/health`} target="_blank" rel="noreferrer">
                  Check /api/health
                </a>
                <Link to="/settings" className="font-semibold text-red-950 underline">
                  Connection settings
                </Link>
              </div>
            </div>
          </div>
        </Card>
      ) : null}

      {warnings.length > 0 ? (
        <Card className="mt-4 border-amber-200 bg-amber-50/80 p-4">
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 text-amber-700" />
            <div>
              <div className="font-semibold text-amber-900">System warnings</div>
              <ul className="mt-1 list-disc pl-5 text-sm text-amber-900">
                {warnings.map((w) => (
                  <li key={w}>{w}</li>
                ))}
              </ul>
            </div>
          </div>
        </Card>
      ) : null}

      <div className="mt-8">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-xl font-semibold">Recent sessions</h2>
          <Link to="/sessions" className="text-sm font-semibold text-[var(--color-brand)]">
            View all
          </Link>
        </div>
        <Card className="overflow-hidden">
          <table className="w-full text-left text-sm">
            <thead className="bg-slate-50 text-[var(--color-muted)]">
              <tr>
                <th className="px-4 py-3 font-semibold">Patient</th>
                <th className="px-4 py-3 font-semibold">Procedure</th>
                <th className="px-4 py-3 font-semibold">Date</th>
                <th className="px-4 py-3 font-semibold">Status</th>
                <th className="px-4 py-3 font-semibold" />
              </tr>
            </thead>
            <tbody>
              {(sessions.data ?? []).slice(0, 8).map((s) => (
                <tr key={s.public_id} className="border-t border-[var(--color-line)]">
                  <td className="px-4 py-3">{s.patient_name}</td>
                  <td className="px-4 py-3">{titleCase(s.display_procedure_name)}</td>
                  <td className="px-4 py-3 whitespace-nowrap">{formatDate(s.procedure_date)}</td>
                  <td className="px-4 py-3">
                    <Badge
                      tone={
                        s.status === 'recording'
                          ? 'danger'
                          : s.status === 'interrupted' || s.status === 'error'
                            ? 'warn'
                            : s.status === 'stopped' || s.status === 'completed'
                              ? 'ok'
                              : 'brand'
                      }
                    >
                      {s.status}
                    </Badge>
                  </td>
                  <td className="px-4 py-3 text-right">
                    <div className="flex justify-end gap-1">
                      <Link to={`/sessions/${s.public_id}/record`}>
                        <Button variant="outline" size="sm">
                          <Video className="h-4 w-4" />
                          Open
                        </Button>
                      </Link>
                      <DeleteSessionButton session={s} />
                    </div>
                  </td>
                </tr>
              ))}
              {(sessions.data ?? []).length === 0 ? (
                <tr>
                  <td colSpan={5} className="px-4 py-10 text-center text-[var(--color-muted)]">
                    No sessions yet. Create a new session to begin.
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </Card>
      </div>

      {previewOpen ? (
        <div
          className="fixed inset-0 z-40 flex items-center justify-center bg-slate-950/55 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="camera-preview-title"
          onClick={() => setPreviewOpen(false)}
        >
          <Card className="w-full max-w-3xl overflow-hidden">
            <div onClick={(e) => e.stopPropagation()}>
              <div className="flex items-start justify-between gap-3 border-b border-[var(--color-line)] px-5 py-4">
                <div>
                  <h2 id="camera-preview-title" className="text-lg font-semibold">
                    Camera preview
                  </h2>
                  <p className="mt-1 text-sm text-[var(--color-muted)]">
                    Confirm a live picture before starting a session. Video stays on this PC.
                  </p>
                </div>
                <Button type="button" variant="ghost" size="sm" onClick={() => setPreviewOpen(false)}>
                  <X className="h-4 w-4" />
                  Close
                </Button>
              </div>
              <div className="aspect-video bg-slate-900">
                <LivePreview previewPath="/api/capture/preview.jpg" alt="Live capture device preview" />
              </div>
              <div className="flex flex-wrap items-center justify-between gap-3 px-5 py-4">
                <div className="text-sm text-[var(--color-muted)]">
                  {h?.camera_names?.[0] || 'Using the preferred capture device or the simulator'}
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    disabled={retryCamera.isPending}
                    onClick={() => retryCamera.mutate()}
                  >
                    <RefreshCw className={`h-4 w-4 ${retryCamera.isPending ? 'animate-spin' : ''}`} />
                    Retry camera
                  </Button>
                  <Link to="/sessions/new" onClick={() => setPreviewOpen(false)}>
                    <Button type="button">
                      <Plus className="h-4 w-4" />
                      New Session
                    </Button>
                  </Link>
                </div>
              </div>
            </div>
          </Card>
        </div>
      ) : null}
    </div>
  )
}

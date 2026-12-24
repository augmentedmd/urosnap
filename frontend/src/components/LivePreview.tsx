import { useEffect, useRef, useState } from 'react'
import { serviceUrl } from '@/lib/runtime'

type Props = {
  sessionId?: string
  /** Override the polled JPEG path (Dashboard session-less camera check). */
  previewPath?: string
  className?: string
  alt?: string
  /** When true, dim the last frame and show a reconnect banner (scrambled/flood recover). */
  recovering?: boolean
  recoveringLabel?: string
}

/**
 * Cross-origin-safe live preview.
 *
 * Cloudflare HTTPS UI cannot reliably use <img src="http://127.0.0.1/...mjpg">
 * (mixed content / private-network). Poll a single JPEG via fetch with the
 * desktop token instead, and render a blob URL.
 */
export function LivePreview({
  sessionId,
  previewPath,
  className,
  alt = 'Live endoscopy preview',
  recovering = false,
  recoveringLabel = 'Reconnecting capture…',
}: Props) {
  const framePath =
    previewPath ?? (sessionId ? `/api/sessions/${sessionId}/preview.jpg` : '/api/capture/preview.jpg')
  const [src, setSrc] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const blobRef = useRef<string | null>(null)

  useEffect(() => {
    let cancelled = false
    let timer: number | undefined

    const revoke = () => {
      if (blobRef.current) {
        URL.revokeObjectURL(blobRef.current)
        blobRef.current = null
      }
    }

    const tick = async () => {
      try {
        const res = await fetch(
          serviceUrl(`${framePath}?t=${Date.now()}`),
          {
            headers: { 'X-Desktop-Token': 'local-desktop-dev-token' },
            cache: 'no-store',
          },
        )
        if (!res.ok) {
          // 503 while warming up is expected — keep polling quietly.
          if (!cancelled) setError(res.status === 503 ? null : `HTTP ${res.status}`)
        } else {
          const blob = await res.blob()
          if (!cancelled) {
            const next = URL.createObjectURL(blob)
            // Swap image src before revoking the previous blob so the <img> never
            // briefly goes blank / sticks on an old synthetic frame.
            setSrc(next)
            if (blobRef.current) URL.revokeObjectURL(blobRef.current)
            blobRef.current = next
            setError(null)
          }
        }
      } catch (err) {
        if (!cancelled) {
          setError((err as Error).message || 'Preview unavailable')
        }
      } finally {
        if (!cancelled) {
          timer = window.setTimeout(() => void tick(), 250)
        }
      }
    }

    void tick()
    return () => {
      cancelled = true
      if (timer) window.clearTimeout(timer)
      revoke()
    }
  }, [framePath])

  return (
    <div className={`relative h-full w-full bg-slate-900 ${className ?? ''}`}>
      {src ? (
        <img
          src={src}
          alt={alt}
          className={`h-full w-full object-contain transition-opacity ${recovering ? 'opacity-35' : ''}`}
        />
      ) : (
        <div className="flex h-full items-center justify-center px-6 text-center text-sm text-white/70">
          {error ? `Waiting for local preview… (${error})` : 'Connecting to local preview…'}
        </div>
      )}
      {recovering ? (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-slate-950/55 px-6">
          <div className="rounded-md bg-amber-500/95 px-4 py-2 text-center text-sm font-semibold text-slate-950 shadow">
            {recoveringLabel}
          </div>
        </div>
      ) : null}
    </div>
  )
}

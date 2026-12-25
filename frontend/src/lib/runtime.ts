/**
 * OpenSnap runtime wiring for Cloudflare-hosted UI + local processing.
 *
 * The Cloudflare Worker/Pages origin may serve only static UI assets.
 * All clinical API, media, recording, and PDF traffic goes to the local
 * recording service and never through Cloudflare.
 */

const STORAGE_SERVICE = 'opensnap_service_url'

function normalizeBase(url: string): string {
  return url.trim().replace(/\/+$/, '')
}

function isLoopbackHost(hostname: string): boolean {
  return hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '[::1]'
}

/** True when the SPA is being served from the same origin as the local API. */
export function isSameOriginService(): boolean {
  if (typeof window === 'undefined') return true
  if (isServedByLocalService()) return true
  const configured = getStoredServiceUrl()
  if (!configured) {
    return isLoopbackHost(window.location.hostname)
  }
  try {
    const service = new URL(configured)
    return service.origin === window.location.origin
  } catch {
    return false
  }
}

/** True when UI is hosted away from the Windows recorder (e.g. Cloudflare). */
export function isRemoteUiShell(): boolean {
  if (typeof window === 'undefined') return false
  return !isLoopbackHost(window.location.hostname)
}

/**
 * True when this page was loaded from the recording service on this PC, so the API
 * is always same-origin.
 */
function isServedByLocalService(): boolean {
  return isLoopbackHost(window.location.hostname)
}

export function getStoredServiceUrl(): string {
  if (typeof window === 'undefined') return ''
  return window.localStorage.getItem(STORAGE_SERVICE) || ''
}

export function setStoredServiceUrl(url: string): void {
  const normalized = normalizeBase(url)
  if (!normalized) {
    window.localStorage.removeItem(STORAGE_SERVICE)
    return
  }
  window.localStorage.setItem(STORAGE_SERVICE, normalized)
}

/**
 * Base URL for the local recording service.
 * Empty string means same-origin (local FastAPI serving the SPA).
 */
export function getServiceBaseUrl(): string {
  if (typeof window !== 'undefined' && isServedByLocalService()) return ''
  const stored = getStoredServiceUrl()
  if (stored) return stored

  const env = import.meta.env.VITE_LOCAL_SERVICE_URL as string | undefined
  if (env) return normalizeBase(env)

  if (typeof window !== 'undefined' && !isLoopbackHost(window.location.hostname)) {
    // Cloudflare (or any remote) hosted UI defaults to local workstation service.
    return 'http://127.0.0.1:8000'
  }
  return ''
}

/** Resolve an API/media path against the local recording service. */
export function serviceUrl(path: string): string {
  const base = getServiceBaseUrl()
  if (!path.startsWith('/')) {
    return base ? `${base}/${path}` : `/${path}`
  }
  return `${base}${path}`
}

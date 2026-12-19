// "A deploy is running": set when the deploy status says so (DeployBanner,
// settings). While set, requests that hit the restart (502/503/504, no
// connection) wait and retry instead of showing "Error: 502" everywhere —
// at the end of a deploy web, chat and workers restart for about a minute
// (user 2026-12-19). Cleared when the deploy is over; expires on its own.

const KEY = 'at.deploying'
const MAX_MS = 20 * 60_000

export function setDeploying(on: boolean): void {
  try {
    if (on) localStorage.setItem(KEY, String(Date.now()))
    else localStorage.removeItem(KEY)
  } catch { /* private mode */ }
  window.dispatchEvent(new Event('at:deploying'))
}

export function deploying(): boolean {
  try {
    const t = Number(localStorage.getItem(KEY) || 0)
    return t > 0 && Date.now() - t < MAX_MS
  } catch {
    return false
  }
}

/** Status codes of a service that is restarting behind the proxy. */
export const RESTARTING = new Set([502, 503, 504])

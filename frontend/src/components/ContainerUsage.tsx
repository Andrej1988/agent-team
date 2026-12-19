import { useCallback, useEffect, useRef, useState } from 'react'
import { ChevronDown, ChevronRight, Pause, Play } from 'lucide-react'
import type { ContainerPauseResult, ContainerUsage as Usage } from '../api/client'

const POLL_MS = 10_000
const LIMIT_TRUST_MB = 65536 // a container without its own limit reports the host's RAM

const num = (n: number) => n.toLocaleString('de-DE', { maximumFractionDigits: 1 })
const gb = (mb: number) => num(mb / 1024)

function runtime(startedAt?: number | null): string {
  if (!startedAt) return '–'
  const s = Math.max(0, Math.floor(Date.now() / 1000 - startedAt))
  if (s < 60) return `${s} s`
  if (s < 3600) return `${Math.floor(s / 60)} min`
  if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`
  return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`
}

/** CPU/RAM of the containers an agent session or task owns, plus pause/resume.
    Renders nothing when there are no containers and no held pause; while the
    usage source is unavailable a held pause still shows its hint and Fortsetzen. */
export default function ContainerUsage({ load, toggle }: {
  load: () => Promise<Usage>
  toggle: (on: boolean) => Promise<ContainerPauseResult>
}) {
  const [data, setData] = useState<Usage | null>(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')

  // Callers pass inline closures; keep the latest in a ref so polling is not restarted every render.
  const loadRef = useRef(load)
  loadRef.current = load
  const refresh = useCallback(() => loadRef.current().then(setData, () => setData(null)), [])

  useEffect(() => {
    let timer: ReturnType<typeof setInterval> | null = null
    const stop = () => { if (timer !== null) { clearInterval(timer); timer = null } }
    const start = () => {
      stop()
      if (document.visibilityState !== 'visible') return
      refresh()
      timer = setInterval(refresh, POLL_MS)
    }
    const onVis = () => start()
    start()
    document.addEventListener('visibilitychange', onVis)
    return () => { stop(); document.removeEventListener('visibilitychange', onVis) }
  }, [refresh])

  if (!data) return null
  const heldPause = !!(data.paused_at || data.user_paused_at)
  if (!heldPause && (!data.available || !data.count)) return null
  const running = data.running ?? 0
  const paused = data.paused ?? 0
  const list = data.containers ?? []
  const showLimit = list.length > 0 && list.every((c) => c.mem_limit_mb > 0 && c.mem_limit_mb < LIMIT_TRUST_MB)
  const action: 'pause' | 'resume' | null = running > 0 ? 'pause' : (paused > 0 || heldPause) ? 'resume' : null

  const click = async () => {
    if (!action) return
    setBusy(true)
    setNote('')
    try {
      const r = await toggle(action === 'pause')
      const sk = (r.skipped ?? []).map((s) => (s.name ? `${s.name}: ${s.reason}` : s.reason))
      if (sk.length) setNote(`Übersprungen: ${sk.join('; ')}`)
    } catch (e) {
      setNote(String(e))
    } finally {
      setBusy(false)
      refresh()
    }
  }

  return (
    <div className="text-xs text-slate-300">
      <div className="flex flex-wrap items-center gap-2">
        {data.available && (
          <button onClick={() => setOpen(!open)} className="flex items-center gap-1 text-left hover:text-white">
            {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
            {data.count ?? 0} Container · CPU {num(data.cpu_cores ?? 0)} Kerne · RAM {gb(data.mem_mb ?? 0)}
            {showLimit ? ` / ${gb(data.mem_limit_mb ?? 0)}` : ''} GB
            {paused > 0 && running === 0 ? ' · pausiert' : ''}
          </button>
        )}
        {action && (
          <button onClick={click} disabled={busy}
            title="Pausierte Container behalten ihren Speicher und geben im gemeinsamen Speicher-Topf keinen Platz frei."
            className="flex items-center gap-1 whitespace-nowrap rounded border border-slate-600 px-2 py-1 text-xs text-slate-300 hover:text-white disabled:opacity-50">
            {action === 'pause' ? <Pause size={12} /> : <Play size={12} />}
            {action === 'pause' ? 'Pausieren' : 'Fortsetzen'}
          </button>
        )}
        {data.user_paused_at
          ? <span className="text-amber-300">Task ist pausiert, startet beim Fortsetzen</span>
          : data.paused_at && !data.count
            ? <span className="text-amber-300">Autopilot pausiert, läuft beim Fortsetzen weiter</span>
            : null}
      </div>
      {note && <div className="mt-1 text-amber-300">{note}</div>}
      {open && data.available && (
        <table className="mt-1 w-full text-left text-[11px] text-slate-400">
          <thead>
            <tr><th className="pr-2 font-normal">Name</th><th className="pr-2 font-normal">Zustand</th><th className="pr-2 font-normal">Laufzeit</th><th className="pr-2 font-normal">CPU</th><th className="font-normal">RAM</th></tr>
          </thead>
          <tbody>
            {list.map((c) => (
              <tr key={c.name}>
                <td className="break-all pr-2">{c.name}</td>
                <td className="pr-2">{c.status}</td>
                <td className="pr-2">{runtime(c.started_at)}</td>
                <td className="pr-2">{num(c.cpu_cores)}</td>
                <td>{gb(c.mem_mb)} GB</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}

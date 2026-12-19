// Shows on every page while the agent team redeploys itself, so the short
// errors during the restart at the end make sense (user 2026-12-19).
import { useEffect, useState } from 'react'
import { Loader2 } from 'lucide-react'
import { api, type DeployStatus } from '../api/client'
import { deploying, setDeploying } from '../deployState'

export default function DeployBanner() {
  const [st, setSt] = useState<DeployStatus | null>(null)
  const [down, setDown] = useState(false)      // status not reachable while deploying = restart
  const [on, setOn] = useState(deploying())
  useEffect(() => {
    let timer = 0
    const load = async () => {
      try {
        const s = await api.deploy.status()
        setSt(s); setDown(false)
        const running = s.job?.state === 'running' || !!s.queued
        setDeploying(running)
      } catch {
        setDown(deploying())
      }
      setOn(deploying())
      timer = window.setTimeout(load, deploying() ? 5_000 : 60_000)
    }
    void load()
    const wake = () => { window.clearTimeout(timer); void load() }
    const flag = () => setOn(deploying())
    window.addEventListener('at:deploying', flag)
    window.addEventListener('at:deploy-started', wake)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('at:deploying', flag)
      window.removeEventListener('at:deploy-started', wake)
    }
  }, [])
  if (!on || (!st?.enabled && !down)) return null
  const commit = (st?.queued?.commit ?? st?.job?.commit ?? '').slice(0, 7)
  const text = down
    ? 'Dienste starten nach dem Deploy neu — kurz keine Verbindung, gleich wieder da.'
    : st?.queued && st.job?.state !== 'running'
      ? `Deploy ${commit} wartet auf laufende Stufen bzw. den Deployer …`
      : `Deploy ${commit} läuft — am Ende starten die Dienste neu, kurze Fehler sind dann normal.`
  return (
    <div className="border-b border-sky-800 bg-sky-950/90 px-4 py-1.5 text-center text-xs text-sky-200">
      <Loader2 size={12} className="mr-1.5 inline animate-spin align-[-2px]" />
      {text}
    </div>
  )
}

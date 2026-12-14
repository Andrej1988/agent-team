// Task complexity: picks the model per role (src/agent_team/complexity.py)
// to save usage. Lead / refine / planner estimate it; the user's choice
// sticks and applies from the next stage.
import { useState } from 'react'
import { api, type Complexity, type Task } from '../../api/client'
import { pillCls, PillRow } from '../nav/Pills'

export const COMPLEXITY_LABEL: Record<Complexity, string> = { low: 'niedrig', medium: 'mittel', high: 'hoch' }
// Kept in sync with MATRIX in complexity.py: heavy / normal / light role.
export const COMPLEXITY_MODELS: Record<Complexity, string> = {
  low: 'schwer Sonnet · normal Sonnet · leicht Haiku',
  medium: 'schwer Opus · normal Sonnet · leicht Sonnet',
  high: 'schwer Opus · normal Opus · leicht Sonnet',
}
const LEVELS: Complexity[] = ['low', 'medium', 'high']
const FINAL = new Set(['done', 'closed'])

export function ComplexityChip({ task }: { task: Pick<Task, 'complexity'> }) {
  if (!task.complexity) return null
  return <span className="shrink-0 rounded bg-slate-700/70 px-1.5 text-[10px] text-slate-300"
    title={COMPLEXITY_MODELS[task.complexity]}>{COMPLEXITY_LABEL[task.complexity]}</span>
}

export function ComplexityPicker({ task, onSaved }: { task: Task; onSaved: (t: Task) => void }) {
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const editable = !FINAL.has(task.status)
  const set = async (c: Complexity) => {
    if (busy || c === task.complexity) return
    setBusy(true); setErr(null)
    try { onSaved(await api.tasks.setComplexity(task.id, c)) } catch (e) { setErr(String(e)) } finally { setBusy(false) }
  }
  const cur = task.complexity ?? null
  return (
    <div className="mt-1 rounded border border-slate-700 bg-slate-900 p-3">
      <div className="mb-1 flex items-center gap-2 text-[10px] uppercase tracking-wider text-slate-400">
        Komplexität {!cur && <span className="normal-case tracking-normal text-slate-500">— noch nicht eingeschätzt</span>}
      </div>
      <PillRow label="Komplexität">
        {LEVELS.map((c) => (
          <button key={c} disabled={!editable || busy} className={pillCls(cur === c)} onClick={() => set(c)}>
            {COMPLEXITY_LABEL[c]}
          </button>
        ))}
      </PillRow>
      <div className="mt-1 text-[11px] text-slate-400">
        {cur ? COMPLEXITY_MODELS[cur] : 'ohne Einstufung: feste Modelle der Rollen'}
        {task.complexity_note && <span className="text-slate-500"> · {task.complexity_note}</span>}
      </div>
      {editable && task.status !== 'new' && task.status !== 'refined' && task.status !== 'backlog' && (
        <div className="text-[11px] text-slate-500">Änderung gilt ab der nächsten Stufe.</div>
      )}
      {err && <div className="mt-1 text-xs text-rose-300">{err}</div>}
    </div>
  )
}

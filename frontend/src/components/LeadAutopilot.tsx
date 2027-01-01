import { useEffect, useState } from 'react'
import { ChevronDown, ChevronRight, Repeat } from 'lucide-react'
import { api, type LeadAutopilot as State } from '../api/client'

const when = (ts: number) => new Date(ts * 1000).toLocaleString('de-DE', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })

function entry(e: State['log'][number]): string {
  if (e.event === 'switch') return e.on ? 'eingeschaltet' : 'ausgeschaltet'
  if (e.event === 'reopened') return `#${e.task} von dir wieder geöffnet, Autopilot aus`
  if (e.event === 'failed') return `#${e.task} nicht abgeschlossen: ${e.error ?? 'Fehler'}`
  if (e.event === 'retest') return `#${e.task} ${e.title ?? ''}: Tests neu gestartet (Versuch ${e.n ?? '?'})`
  if (e.event === 'started') return `#${e.task} ${e.title ?? ''} selbst gestartet`
  if (e.event === 'start_failed') return `#${e.task} nicht gestartet: ${e.error ?? 'Fehler'}`
  if (e.event === 'start_switch') return e.on ? 'Selbst starten eingeschaltet' : 'Selbst starten ausgeschaltet'
  if (e.event === 'releasing') return `#${e.task} ${e.title ?? ''}: Rollout selbst gestartet`
  if (e.event === 'released') return `#${e.task} ${e.title ?? ''} ausgerollt, alle Dienste laufen`
  if (e.event === 'release_failed') return `#${e.task} Rollout nicht geklappt: ${e.error ?? 'Fehler'}`
  if (e.event === 'release_held') return `#${e.task} ${e.title ?? ''}: Rollout verschoben, wird erst noch einmal geprüft`
  if (e.event === 'release_switch') return e.on ? 'Selbst ausrollen eingeschaltet' : 'Selbst ausrollen ausgeschaltet'
  if (e.event === 'stuck') return `Stillstand gemeldet: ${e.title ?? ''}`
  return `#${e.task} ${e.title ?? ''} abgeschlossen`
}

type Answers = NonNullable<State['answers']>

/** The trial with decisions: its guess beside my own step. It never acts. */
function AnswersTrial({ a }: { a: Answers }) {
  const judged = a.same + a.different
  return (
    <div className="mt-2 border-t border-slate-800 pt-1">
      <p>Entscheidungen, nur zur Probe: {judged ? `${a.same} von ${judged} wie du` : 'noch kein Vergleich'}
        {a.unclear > 0 && `, ${a.unclear} mit eigenem Text (bitte selbst vergleichen)`}
        {a.open > 0 && `, ${a.open} noch ohne Schritt von dir`}
        {a.void > 0 && `, ${a.void} hinfällig (ging ohne dich weiter)`}
        {a.left > 0 && `. ${a.left} hätte er dir überlassen`}. Er führt davon nichts aus, auch nicht eingeschaltet.</p>
      <ul className="mt-1 space-y-1">
        {a.log.map((e) => (
          <li key={`${e.ts}-${e.task}`}>
            <span className="text-slate-500">{when(e.ts)}</span> #{e.task} {e.did === null ? '…' : e.same === null ? '?' : e.same ? '✓' : '✗'} Er: „{e.guess}“
            {e.did !== null && !e.same && <> · Du: „{e.did}“</>}
          </li>))}
      </ul>
    </div>
  )
}

type ReleaseTrial = NonNullable<State['release_trial']>

/** Rolling out on trial: what it would have done with each finished task, and how my own rollout ended. */
function ReleasesTrial({ t }: { t: ReleaseTrial }) {
  return (
    <div className="mt-2 border-t border-slate-800 pt-1">
      <p>Ausrollen, nur zur Probe: {t.would + t.left === 0 ? 'noch kein fertiger Task.'
        : `${t.would} hätte er selbst ausgerollt (${t.good} gingen gut, ${t.bad} nicht), ${t.left} hätte er dir überlassen.`} Er rollt hier nichts aus.</p>
      <ul className="mt-1 space-y-1">
        {t.log.map((e) => (
          <li key={`${e.task}-${e.ts}`}>
            <span className="text-slate-500">{when(e.ts)}</span> #{e.task} {e.title}: {e.reasons.length ? `dir überlassen (${e.reasons.join('; ')})` : 'hätte er ausgerollt'}
            {e.ok !== null && (e.ok ? ' · Rollout ging gut' : ' · Rollout ging schief')}
          </li>))}
      </ul>
    </div>
  )
}

/** Switch of the lead's autopilot, how its trial went and what it closed.
    The list comes from the web app's own record, not from the chat. */
export default function LeadAutopilot({ project, refresh }: { project: string; refresh: string }) {
  const [s, setS] = useState<State | null>(null)
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => { api.leadAutopilot.get(project).then(setS, () => setS(null)) }, [project, refresh])
  if (!s) return null

  const { cases, needed, objections } = s.trial
  const trial = `${cases} von ${needed} Fällen` + (objections.length ? `, bei ${objections.map((t) => `#${t}`).join(', ')} wolltest du noch etwas` : ', keine Einwände')
  const ready = cases >= needed && !objections.length
  const toggle = () => {
    if (!s.on && !window.confirm(`Autopilot einschalten? Der Lead schließt dann fertige Tasks selbst ab, wenn alle Prüfungen bestehen, höchstens ${s.max_closes} pro Lauf. Abgebrochene Testläufe startet er neu, höchstens zweimal.`
      + (ready ? '' : `\n\nDie Probe ist noch nicht bestanden: ${trial}.`))) return
    setError('')
    api.leadAutopilot.set(project, !s.on).then(setS, (e) => setError(String(e)))
  }
  const st = s.start
  const toggleStart = () => {
    if (!st) return
    if (!st.on && !window.confirm(`Klare Tasks selbst starten? Der Lead startet dann ohne deinen Tipp, was klar nötig ist: ${st.max_level === 'high' ? 'jeder Aufwand' : st.max_level === 'low' ? 'Aufwand niedrig' : 'Aufwand niedrig oder mittel'}, kein echtes Geld, keine Kosten oder Abos, nichts an der Sicherheit, nichts endgültig löschen, keine Rechtstexte. ${st.live_data ? 'Falsche Live-Daten darf er korrigieren.' : 'Live-Daten ändert er nicht.'} Höchstens ${st.per_day} am Tag und ${st.running} gleichzeitig. Rückfragen${s.release?.on ? '' : ' und Rollouts'} bleiben bei dir.`)) return
    setError('')
    api.leadAutopilot.setStart(project, !st.on).then(setS, (e) => setError(String(e)))
  }
  const rel = s.release
  const toggleRelease = () => {
    if (!rel) return
    if (!rel.on && !window.confirm(`Fertige Tasks selbst ausrollen? Das gilt für Tasks, die der Autopilot selbst gestartet hat. Er rollt nur aus, wenn alle Stufen bestanden und die Tests grün sind und keine rote Linie berührt ist. Änderungen an Einstellungen, Datenbank-Schema, Anmeldung und Rechtstexten bleiben bei dir. Immer nur ein Rollout zur selben Zeit, höchstens ${rel.per_day} am Tag. Danach wird geprüft, ob alle Dienste laufen. Wenn nicht, kommt der alte Stand zurück, du bekommst eine Meldung, und dieser Schalter geht aus.`)) return
    setError('')
    api.leadAutopilot.setRelease(project, !rel.on).then(setS, (e) => setError(String(e)))
  }
  return (
    <div className="border-b border-slate-800 px-3 py-1 text-xs text-slate-400">
      <div className="flex items-center gap-2">
        <button onClick={() => setOpen(!open)} aria-expanded={open} className="flex min-w-0 items-center gap-1 text-left hover:text-white">
          {open ? <ChevronDown size={12} className="shrink-0" /> : <ChevronRight size={12} className="shrink-0" />}
          <Repeat size={12} className={`shrink-0 ${s.on ? 'text-amber-300' : ''}`} />
          <span className="truncate">Autopilot {s.on ? 'an: schließt fertige Tasks ab, startet abgebrochene Tests neu' : `aus${s.note ? ` (${s.note})` : ''} · Probe: ${trial}`}</span>
        </button>
        <button onClick={toggle} className={`ml-auto shrink-0 rounded border px-2 py-0.5 ${s.on
          ? 'border-amber-500/70 text-amber-200' : 'border-slate-600 text-slate-300 hover:text-white'}`}>
          {s.on ? 'Ausschalten' : 'Einschalten'}
        </button>
      </div>
      {st && s.on && (
        <div className="mt-1 flex items-center gap-2">
          <span className="min-w-0 truncate pl-7">{st.on ? `Klare Tasks startet er selbst (heute ${st.today} von ${st.per_day})`
            : `Klare Tasks selbst starten: aus${st.note ? ` (${st.note})` : ''}`}</span>
          <button onClick={toggleStart} className={`ml-auto shrink-0 rounded border px-2 py-0.5 ${st.on
            ? 'border-amber-500/70 text-amber-200' : 'border-slate-600 text-slate-300 hover:text-white'}`}>
            {st.on ? 'Ausschalten' : 'Einschalten'}
          </button>
        </div>
      )}
      {rel && s.on && (
        <div className="mt-1 flex items-center gap-2">
          <span className="min-w-0 truncate pl-7">{rel.on ? `Fertige Tasks rollt er selbst aus (heute ${rel.today} von ${rel.per_day})`
            : `Fertige Tasks selbst ausrollen: aus${rel.note ? ` (${rel.note})` : ''}`}</span>
          <button onClick={toggleRelease} className={`ml-auto shrink-0 rounded border px-2 py-0.5 ${rel.on
            ? 'border-amber-500/70 text-amber-200' : 'border-slate-600 text-slate-300 hover:text-white'}`}>
            {rel.on ? 'Ausschalten' : 'Einschalten'}
          </button>
        </div>
      )}
      {error && <div className="mt-1 text-rose-300">{error}</div>}
      {open && (
        <div className="max-h-48 overflow-y-auto py-1">
          <p>Abschließen heißt: Der Chat eines erledigten Tasks wird archiviert. Offene Punkte brauchen vorher einen Folge-Task. Öffnest du einen wieder, geht der Autopilot aus.
            Einwände in der Probe zählen nur, wenn du im Task-Chat geschrieben oder dort etwas angetippt hast.</p>
          {s.on && <p className="mt-1">Probe: {trial}</p>}
          {s.on && rel && rel.waiting.length > 0 && (
            <ul className="mt-1 space-y-0.5">
              {rel.waiting.map((w) => <li key={w.task}>#{w.task} {w.title}: {w.reasons.length ? `Rollout wartet auf dich (${w.reasons.join('; ')})`
                : !rel.on ? 'Rollout wartet auf dich (Selbst ausrollen ist aus)'
                : w.hold || rel.hold ? `rollt er danach selbst aus (${w.hold || rel.hold})` : 'rollt er gleich selbst aus'}</li>)}
            </ul>)}
          <ul className="mt-1 space-y-0.5">
            {s.log.map((e, i) => <li key={`${e.ts}-${i}`}><span className="text-slate-500">{when(e.ts)}</span> {entry(e)}</li>)}
            {!s.log.length && <li>Noch kein Eintrag.</li>}
          </ul>
          {s.answers && <AnswersTrial a={s.answers} />}
          {s.release_trial && <ReleasesTrial t={s.release_trial} />}
        </div>
      )}
    </div>
  )
}

// When is an open chat card over? Plain functions, tested in cards.test.mjs.

type CardTask = { id: number; status: string; mode?: string | null; chat_archived?: boolean }
type CardButton = { data: string }

// The task a card is about: proposal (start:<id>), tidy card (park/close/done/
// delete/keep:<id>, merge:<id>:<into>) or a step of a started task. Cards
// without such a button (✅ steps: apply, deploy, archive) never go stale.
export const CARD_TASK = /^(?:start|park|close|done|delete|keep|merge|retry|replan|next|skip|opt|own|resume|restore|finish|goto):(\d+)/
const TIDY_CARD = /^(?:keep|delete|merge):/
// Lead cards for a done task (finish = archive its chat) or a stopped one
// that waits for the user (goto only): over once the task chat is archived,
// a waiting task runs on, or the task is closed (user 2026-12-19).
const CLOSEOUT_CARD = /^(?:finish|goto):/
// "Selbst gestartet" (stop + goto): stays while the task can still be stopped.
const STARTED_CARD = /^(?:stop|goto):/
const STOPPABLE = new Set(['planning', 'running', 'awaiting_input', 'plan_ready'])
const WAITING = new Set(['plan_ready', 'awaiting_input', 'blocked', 'failed'])

function taskFinished(t: CardTask): string | null {
  if (t.status === 'done') return `#${t.id} schon erledigt`
  if (t.status === 'closed') return `#${t.id} geschlossen`
  if (t.status === 'backlog') return `#${t.id} im Backlog`
  return null
}

// Before a start tap: the task has gone somewhere else already.
export function taskMovedOn(t: CardTask): string | null {
  return taskFinished(t) ?? (t.mode === 'pipeline' ? `#${t.id} läuft bereits` : null)
}

// Buttons from before they named what they mean: an answer without the
// question's attempt (opt:<task>:<seq>:<i>, own:<task>:<seq>) and "next"
// without the stage (next:<task>). They could hit another question or stage
// by now, so they count as over and a tap sends nothing.
const OLD_BUTTON = /^(?:opt:\d+:\d+:\d+|own:\d+:\d+|next:\d+)$/
export const oldButton = (data: string): boolean => OLD_BUTTON.test(data)
// The buttons a question / "next stage" card is about. Such a card is over
// once none of them is possible, whatever its general buttons (close, re-plan) say.
const STEP_BUTTON = /^(?:opt|own|next):/

// A card is over when none of its buttons is possible any more. A stopped
// task is a pipeline task too — its way-out buttons have to stay.
export function cardOutdated(r: { task: CardTask; actions: CardButton[] }, buttons: CardButton[]): string | null {
  if (buttons.some((b) => TIDY_CARD.test(b.data))) return taskFinished(r.task)
  if (buttons.length && buttons.every((b) => CLOSEOUT_CARD.test(b.data))) {
    if (r.task.chat_archived) return `#${r.task.id} abgeschlossen`
    if (r.task.status === 'closed') return `#${r.task.id} geschlossen`
    const closeout = buttons.some((b) => b.data.startsWith('finish:'))
    if (!closeout && !WAITING.has(r.task.status)) return r.task.status === 'done' ? `#${r.task.id} erledigt` : `#${r.task.id} läuft weiter`
    return null
  }
  if (buttons.some((b) => b.data.startsWith('stop:')) && buttons.every((b) => STARTED_CARD.test(b.data))) {
    return taskFinished(r.task) ?? (STOPPABLE.has(r.task.status) ? null : `#${r.task.id} gestoppt`)
  }
  const now = new Set(r.actions.map((a) => a.data))
  const own = buttons.filter((b) => CARD_TASK.test(b.data))
  const step = own.filter((b) => STEP_BUTTON.test(b.data))
  if ((step.length ? step : own).some((b) => now.has(b.data))) return null
  return taskFinished(r.task) ?? 'überholt, aktueller Stand steht oben'
}

// What an agent's answer tells the user to do, by the kind of action. The app
// finds this itself: leads say „tippe auf …“ whatever their rules ask for.
const MENTIONS: [RegExp, RegExp][] = [
  [/^done:/, /erledigt abhaken|auf (done|erledigt) setzen/i],
  [/^close:/, /schließen – wird nicht|(task|#\d+)[^.\n]{0,40}schlie(ß|ss)en/i],
  [/^retry:/, /erneut versuchen|nochmal versuchen/i],
  [/^morestages:/, /stufen mehr|mehr stufen|stufen-limit/i],
  [/^replan:/, /neu planen/i],
  [/^apply:/, /ergebnis übernehmen|in \S+ übernehmen|„übernehmen“|auf übernehmen/i],
  [/^next:/, /freigeben|nächste stufe/i],
  [/^resume:/, /weitermachen/i],
  [/^skip:/, /überspringen/i],
  [/^start:/, /starten/i],
  [/^deploy:/, /deployen lassen/i],
  [/^commit:/, /committen lassen|committen \(/i],
  [/^archive:/, /abschließen|archivieren/i],
  [/^restore:/, /wieder öffnen/i],
]

// A clause that names a button but says not now / it would fail / I'll send
// it later is no offer: „… biete ich noch nicht an“, „… schlägt fehl“,
// „Dann schicke ich dir die Karte …“ (User 2026-11-21).
const NOT_AN_OFFER = /\b(nicht|nichts|kein\w*|nie|fehl\w*|bis dahin|sobald|erst (wenn|nach|danach)|schicke dir|biete\w*)\b/i

// The re-plan hint in a lead answer ("Inhalt des Hinweises: …", else the
// "Empfehlung" paragraph). The planner reads the task, not the chat, so the
// re-plan button under that answer carries it along (User 2026-11-21).
export function replanHint(text: string): string {
  const block = /inhalt des hinweises:?\**:?\s*\n?([\s\S]*?)(?:\n\s*\n|$)/i.exec(text)
    ?? /\*\*empfehlung:?\*\*:?([\s\S]*?)(?:\n\s*\n|$)/i.exec(text)
  return (block?.[1] ?? '').replace(/\*\*/g, '').trim()
}

export function mentionedActions<T extends CardButton>(text: string, actions: T[]): T[] {
  const clauses = text.split(/[.!?\n;,]+/).filter((c) => !NOT_AN_OFFER.test(c))
  return actions.filter((a) => MENTIONS.some(([kind, words]) => kind.test(a.data) && clauses.some((c) => words.test(c))))
}

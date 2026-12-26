import { test } from 'node:test'
import assert from 'node:assert/strict'
import { CARD_TASK, cardOutdated, mentionedActions, oldButton, replanHint, taskMovedOn } from './cards.ts'

const stopped = { id: 158, status: 'blocked', mode: 'pipeline' }
const b = (...data) => data.map((d) => ({ data: d }))

test('the card of a stopped pipeline task keeps its buttons', () => {
  // regression: every such card said "läuft bereits" and hid its way out
  const actions = b('replan:158', 'done:158', 'close:158')
  assert.equal(cardOutdated({ task: stopped, actions }, b('replan:158', 'done:158', 'close:158')), null)
})

test('a card is over once none of its buttons is possible', () => {
  const r = { task: { ...stopped, status: 'running' }, actions: b('stop:158') }
  assert.match(cardOutdated(r, b('retry:158:2', 'replan:158')), /überholt/)
  assert.match(cardOutdated({ task: { ...stopped, status: 'done' }, actions: b('archive:158') }, b('done:158')), /schon erledigt/)
})

test('a proposal of a running task is over, of a waiting one not', () => {
  const r = { task: { id: 1, status: 'running', mode: 'pipeline' }, actions: b('stop:1') }
  assert.ok(cardOutdated(r, b('start:1', 'discuss:1', 'park:1')))
  assert.equal(cardOutdated({ task: { id: 1, status: 'new' }, actions: b('start:1', 'park:1') }, b('start:1', 'park:1')), null)
})

test('a tidy card stays until the task is finished', () => {
  assert.equal(cardOutdated({ task: stopped, actions: [] }, b('merge:158:7', 'keep:158')), null)
  assert.match(cardOutdated({ task: { ...stopped, status: 'closed' }, actions: [] }, b('keep:158')), /geschlossen/)
})

test('before a start tap a pipeline task counts as moved on', () => {
  assert.match(taskMovedOn(stopped), /läuft bereits/)
  assert.equal(taskMovedOn({ id: 2, status: 'new', mode: 'single' }), null)
})

test('an answer that tells me to tap something brings the button along', () => {
  const actions = b('retry:57:7', 'replan:57', 'replannote:57', 'done:57', 'close:57')
  const said = 'Für dich noch offen: Tippe bei Task #57 auf „Als erledigt abhaken“, das kann ich nicht für dich tun.'
  assert.deepEqual(mentionedActions(said, actions).map((a) => a.data), ['done:57'])
  assert.deepEqual(mentionedActions('Der Fix ist live, die Tests sind grün.', actions), [])
  // only what is possible now
  assert.deepEqual(mentionedActions(said, b('stop:57')), [])
})

test('a button named while saying "not yet" or "it would fail" is not offered', () => {
  const actions = b('apply:147', 'replan:147', 'done:147')
  const said = 'Das Übernehmen hat nur halb geklappt. Dort gibt es nichts zu übernehmen. '
    + 'Ohne das schlägt ein neues „Übernehmen“ wahrscheinlich gleich wieder fehl, weil Git den Branch noch für belegt hält. '
    + 'Soll ich das machen? Dann räume ich auf und schicke dir direkt die Karte „Ergebnis übernehmen“. '
    + 'Bis dahin biete ich sie bewusst noch nicht an.'
  assert.deepEqual(mentionedActions(said, actions), [])
  assert.deepEqual(mentionedActions('Empfehlung: Ergebnis übernehmen, dann ist alles im Live-Ordner.', actions).map((a) => a.data), ['apply:147'])
})

test('the re-plan hint in a lead answer is found', () => {
  const said = '**Warum gestoppt:** Konflikt.\n\n**Empfehlung:** „Neu planen mit Hinweis“. Inhalt des Hinweises:\n'
    + '- main in task/240 mergen\n- IMP-5/IMP-7 herausnehmen\n\n„Ergebnis übernehmen“ jetzt nicht drücken.'
  assert.equal(replanHint(said), '- main in task/240 mergen\n- IMP-5/IMP-7 herausnehmen')
  assert.equal(replanHint('**Empfehlung:** Neu planen, diesmal ohne Backtest.'), 'Neu planen, diesmal ohne Backtest.')
  assert.equal(replanHint('Alles fertig.'), '')
  // "jetzt nicht drücken" keeps the apply button away
  assert.deepEqual(mentionedActions(said, [{ data: 'apply:240' }, { data: 'replan:240' }]).map((a) => a.data), ['replan:240'])
})


test('closeout and waiting cards end when the task chat is archived or the task runs on', () => {
  const done = { id: 7, status: 'done' }
  assert.equal(cardOutdated({ task: done, actions: [] }, b('finish:7', 'goto:7')), null)
  assert.match(cardOutdated({ task: { ...done, chat_archived: true }, actions: [] }, b('finish:7', 'goto:7')), /abgeschlossen/)
  assert.equal(cardOutdated({ task: stopped, actions: [] }, b('goto:158')), null)
  assert.match(cardOutdated({ task: { ...stopped, status: 'running' }, actions: [] }, b('goto:158')), /läuft weiter/)
})

test('the record of a task the autopilot closed keeps its way back', () => {
  // no card about a pending decision: closed and archived is its normal state
  assert.equal(CARD_TASK.test('unarchive:7'), false)
})

test('a question card is over once the stage asked anew, whatever else it offers', () => {
  const asking = { id: 480, status: 'awaiting_input', mode: 'pipeline' }
  // the stage is at attempt 7 now; the card on top is from attempt 5
  const actions = b('opt:480:13:7:0', 'own:480:13:7', 'skip:480:13', 'stop:480')
  assert.match(cardOutdated({ task: asking, actions }, b('opt:480:13:5:0', 'opt:480:13:5:1', 'own:480:13:5', 'skip:480:13')), /überholt/)
  assert.equal(cardOutdated({ task: asking, actions }, b('opt:480:13:7:0', 'own:480:13:7', 'skip:480:13')), null)
  // a question without options: only "Eigene Antwort"
  assert.match(cardOutdated({ task: asking, actions }, b('own:480:13:6', 'skip:480:13')), /überholt/)
})

test('a "next stage" card is over once another stage is next', () => {
  const waiting = { id: 7, status: 'plan_ready', mode: 'pipeline' }
  const actions = b('next:7:5', 'skip:7:5', 'replan:7', 'done:7', 'close:7')
  // replan/done/close are still possible, but the card was about stage 3
  assert.match(cardOutdated({ task: waiting, actions }, b('next:7:3', 'skip:7:3', 'replan:7', 'done:7', 'close:7')), /überholt/)
  assert.equal(cardOutdated({ task: waiting, actions }, b('next:7:5', 'replan:7', 'done:7', 'close:7')), null)
})

test('cards from before buttons named their question or stage are over', () => {
  for (const d of ['opt:480:13:0', 'own:480:13', 'next:516']) assert.equal(oldButton(d), true, d)
  for (const d of ['opt:480:13:7:0', 'own:480:13:7', 'next:516:3', 'next:516:0', 'skip:480:13', 'retry:5:1', 'start:5'])
    assert.equal(oldButton(d), false, d)
  const asking = { id: 480, status: 'awaiting_input', mode: 'pipeline' }
  const now = b('opt:480:13:7:0', 'own:480:13:7', 'skip:480:13', 'stop:480')
  assert.match(cardOutdated({ task: asking, actions: now }, b('opt:480:13:0', 'own:480:13', 'skip:480:13')), /überholt/)
  const waiting = { id: 516, status: 'plan_ready', mode: 'pipeline' }
  assert.match(cardOutdated({ task: waiting, actions: b('next:516:3', 'done:516', 'close:516') }, b('next:516', 'done:516', 'close:516')), /überholt/)
})

test('the card of a task the autopilot started keeps its stop button until the task ends', () => {
  const card = b('stop:158', 'goto:158')
  for (const status of ['planning', 'running', 'awaiting_input', 'plan_ready']) {
    assert.equal(cardOutdated({ task: { ...stopped, status }, actions: [] }, card), null, status)
  }
  assert.match(cardOutdated({ task: stopped, actions: [] }, card), /gestoppt/)
  assert.match(cardOutdated({ task: { ...stopped, status: 'done' }, actions: [] }, card), /erledigt/)
})

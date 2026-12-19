import { test } from 'node:test'
import assert from 'node:assert/strict'
import { cardOutdated, mentionedActions, replanHint, taskMovedOn } from './cards.ts'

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

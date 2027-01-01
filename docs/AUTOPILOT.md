# Chat-Autopilot

Ein normaler Chat (kein Lead-, Task-, Prüf- oder Dienst-Chat) kann sich selbst
weitertreiben: Button **Autopilot** im Chat-Kopf. Gedacht für Forschung, bei
der ein Agent Experiment für Experiment nach einem belastbaren Ergebnis sucht.

## Ablauf

- Nach jeder fertigen Antwort schickt der Chat-Dienst nach ~20 s die nächste
  Runde (`chat/server.py` `_autopilot_loop`, `runtime.py` `autopilot_tick`).
- Vor jeder Runde fragt er das Nutzungsbudget (`budget.decision(for_tasks=True)`:
  Wochen-Soll-Linie und 5-h-Fenster). Sperrt es, steht „⏸ Autopilot wartet: …“
  im Chat, und er macht von selbst weiter, sobald wieder Luft ist.
- Hat der Nutzer gerade selbst geschrieben, wartet er 3 Minuten.
- Automatische Runden erscheinen als Systemzeile, nicht als Nutzer-Nachricht,
  und landen deshalb nicht als „Neue Antwort“ in der Inbox.

## Pro Chat einstellen

Im Ordner `<data>/chat/<channel>/autopilot/` (vor dem ersten Einschalten anlegen):

- `BRIEF.md`: Forschungsauftrag des Nutzers: Suchraum, Prioritäten,
  Bewertungsmaßstab, Vorwissen. Der Agent liest ihn jede Runde. Bei
  Widerspruch gelten die festen Regeln unten.
- `HOLDOUT`: ein ISO-Datum, ab dem der Testzeitraum beginnt. Fehlt die Datei,
  gilt heute − 365 Tage. Wird nur beim ersten Einschalten gelesen, mit
  Prüfstand gar nicht (siehe unten).

## Runden

- Normale Runde: ein Experiment, vorab eingetragen, danach festgehalten.
- Jede 5. Runde ist eine Recherche-Runde: Paper (arXiv, SSRN) und Code-Repos
  nach neuen Ansätzen durchsuchen und in die Ideenliste des Journals
  schreiben, kein Experiment.
- Höchstens 2 Runden hintereinander an Varianten derselben Idee, dann eine
  andere Dimension des Suchraums.
- Läuft ein langer Job noch, beendet der Agent die Runde mit
  `AUTOPILOT_SLEEP: <Minuten>` (höchstens 240). Die nächste Runde startet erst
  danach, statt alle 20 s nachzusehen.
- Die Rundenzahl läuft über Aus- und Einschalten weiter.
- Jedes fertige Experiment wird im Chat vollständig berichtet, auch ein Fail:
  Hypothese und Kriterium, Aufbau (Zeitraum, Universum, Kosten, Parameter,
  Varianten), Kennzahlen-Tabelle gegen den Benchmark (inkl. Alpha/Beta,
  Deflated Sharpe mit Versuchszahl), Streuung über Varianten/Folds, Urteil,
  Einordnung, Dateipfade.

## Ende

- Klick auf den Button oder **Stopp**.
- Der Agent schreibt `AUTOPILOT_FOUND: …` (Kandidat hat den einmaligen
  Holdout-Test bestanden) oder `AUTOPILOT_STOP: …` auf eine eigene Zeile →
  Autopilot aus, wichtige Meldung (Push). `STOP` nur bei einem harten Hindernis
  (fehlender Zugang, kaputtes Werkzeug, Regel müsste gebrochen werden). Gehen
  die billigen Ideen aus, sucht er neue (Scouting) und nimmt auch teure; statt
  dich zwischen Optionen wählen zu lassen, wählt er selbst und begründet es im
  Journal.
- 3 Runden hintereinander mit Fehler und ohne Antwort → aus, Meldung.

## Regeln gegen Data-Mining

Fest im Runden-Prompt (`AUTOPILOT_PROMPT`), der Agent kann sie nicht ändern:

- **Holdout gesperrt:** Beim ersten Einschalten wird ein Datum festgelegt
  (heute − 365 Tage) und nie mehr verschoben. Daten ab dann sind tabu, bis ein
  Kandidat alle Suchkriterien besteht; dann genau ein Lauf, unverändert,
  Ergebnis endgültig.
- **Jeder Versuch zählt:** Eine JSON-Zeile pro Experiment in `trials.jsonl`.
  Jedes Ergebnis wird mit der Zahl der bisherigen Versuche berichtet (z. B.
  Deflated Sharpe), damit Glück sichtbar bleibt. Das Bestehen-Kriterium steht im
  Brief bzw. im Journal.
- **Vorab eintragen:** Hypothese und Kriterium vor dem Lauf ins `JOURNAL.md`.
- **Nur Forschung:** keine Orders, Deploys, Bot-Änderungen oder Task-Starts.

Journal und Versuche liegen pro Chat unter `<data>/chat/<channel>/autopilot/`.
Der Holdout ist eine Regel für den Agenten, keine technische Datensperre: wer
direkten DB-Zugriff hat, könnte sie brechen. Das Journal macht es prüfbar.

## Mit Prüfstand: die Grenze wandert

Prüft ein eigenes Programm die Kandidaten, braucht der Chat keinen eigenen
Holdout-Test und damit auch kein festes Datum. In `projects.yaml`:

```yaml
projects:
  myproject:
    evidence_chats: {c-myproject-research: 12}   # Chat-Id: gesperrte Monate (1 bis 60)
```

Für diese Chats gilt statt der beiden Holdout-Regeln:

- Gesperrt sind die jüngsten N Monate: ab dem Ersten des Monats, der N Monate
  zurückliegt (UTC). Das Datum wird in jeder Runde neu berechnet und rückt am
  Monatsanfang von selbst weiter, so lernt die Suche aus immer neueren Daten.
  Nennt der im Brief beschriebene Prüfstand ein früheres Datum, gilt das frühere.
- Der Agent testet nie selbst auf den gesperrten Monaten. Er übergibt einen
  Kandidaten, der alle Suchkriterien besteht, unverändert an den Prüfstand und
  sucht weiter. Wie es dem Kandidaten dort geht, fragt, berechnet und
  erschließt er nicht.
- Ein Kandidat beendet die Suche nicht: `AUTOPILOT_FOUND` gibt es hier nicht,
  `AUTOPILOT_STOP` schon.

Wie Kandidaten übergeben werden, steht im `BRIEF.md`. Eine falsche Chat-Id ändert
nichts, der Chat behält dann sein festes Datum. Fällt der Eintrag weg, gilt das
Datum vom ersten Einschalten.

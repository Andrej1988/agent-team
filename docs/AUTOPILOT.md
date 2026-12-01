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

## Ende

- Klick auf den Button oder **Stopp**.
- Der Agent schreibt `AUTOPILOT_FOUND: …` (Kandidat hat den einmaligen
  Holdout-Test bestanden) oder `AUTOPILOT_STOP: …` (braucht den Nutzer) auf eine
  eigene Zeile → Autopilot aus, wichtige Meldung (Push).
- 3 Runden hintereinander mit Fehler und ohne Antwort → aus, Meldung.

## Regeln gegen Data-Mining

Fest im Runden-Prompt (`AUTOPILOT_PROMPT`), der Agent kann sie nicht ändern:

- **Holdout gesperrt:** Beim ersten Einschalten wird ein Datum festgelegt
  (heute − 365 Tage) und nie mehr verschoben. Daten ab dann sind tabu, bis ein
  Kandidat alle Suchkriterien besteht; dann genau ein Lauf, unverändert,
  Ergebnis endgültig.
- **Jeder Versuch zählt:** Eine JSON-Zeile pro Experiment in `trials.jsonl`;
  Signifikanz gegen die Gesamtzahl der Versuche (Deflated Sharpe).
- **Vorab eintragen:** Hypothese und Kriterium vor dem Lauf ins `JOURNAL.md`.
- **Nur Forschung:** keine Orders, Deploys, Bot-Änderungen oder Task-Starts.

Journal und Versuche liegen pro Chat unter `<data>/chat/<channel>/autopilot/`.
Der Holdout ist eine Regel für den Agenten, keine technische Datensperre: wer
direkten DB-Zugriff hat, könnte sie brechen. Das Journal macht es prüfbar.

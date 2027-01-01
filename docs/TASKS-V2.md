# Task-Ablauf: Lead, Freigabe, Chat pro Task, Worktrees

So läuft ein Task in agent-team, und das sind die Regeln, die das Backend
durchsetzt.

Grundsätze:
1. Pro Team gibt es eine **Lead-Rolle**, die aus den Vorschlägen auswählt.
   Ein Task startet erst, wenn der Nutzer ihn **mit dem Lead besprochen und
   freigegeben** hat.
2. **Jeder gestartete Task hat einen eigenen Chat.** Dort steht lesbar, was
   passiert.
3. **„Ausarbeiten“** macht aus einer kurzen Idee eine Spezifikation, und
   zwar vor der Freigabe.
4. Die autonome Arbeit hält sich an das **Budget**. Der Lead schlägt nur so
   viel vor, wie das Budget hergibt.

## Ablauf eines Tasks

```
 Todo ──(Ausarbeiten, optional)──▶ Zur Freigabe ──(User: Freigeben)──▶ In Arbeit ──▶ Erledigt
   ▲                                    │                                 │  ▲
   │ Scout / User / Lead legt an        │ Lead schlägt vor, User          ▼  │ Antwort / Klick
   │                                    │ bespricht im Lead-Chat     Wartet auf dich
   └──── Backlog (später) ◀─────────────┤ ins Backlog                  (Frage, Deploy-Freigabe, Fehler)
         Geschlossen        ◀─────────────┘ zusammenlegen / überholt
```

Sichtbare Zustände (sie sagen, wer dran ist):

| Anzeige          | intern                                            | wer ist dran |
|------------------|---------------------------------------------------|--------------|
| Todo             | `new`                                             | Lead/User    |
| Wird ausgearbeitet | `refining`                                      | Agent        |
| Zur Freigabe     | `refined`, oder vom Lead empfohlen (`proposed_at`) | **User**     |
| In Arbeit        | `planning`, `running`, `plan_ready` mit Autopilot | Agenten      |
| Wartet auf dich  | `awaiting_input`, `blocked`, `failed`, `limit_reached`, wartende Freigabe-Stufe | **User** |
| Erledigt         | `done`                                            | —            |
| Backlog          | `backlog`: soll **später** noch gemacht werden    | —            |
| Geschlossen      | `closed`: wird nicht gemacht (zusammengelegt, überholt, Duplikat, anderweitig gelöst). `lead_note` sagt warum, „Wieder öffnen“ ist möglich | — |

Die Tasks-Seite zeigt das als **Board**, von links nach rechts wie ein Task
läuft: Todo, Zur Freigabe, In Arbeit, Wartet auf dich (hervorgehoben),
Erledigt (letzte 7 Tage). Todo und Erledigt sind auf 8 Karten eingeklappt.
Eine Suche (#Nummer oder Stichwort) filtert alle Spalten. Jede Karte nennt den
nächsten Schritt (z. B. „Frage offen · Stufe 3/5“, „nicht übernommen“) und
bietet die passende Aktion als Link in den Task- bzw. Lead-Chat. Ziehen per
Drag & Drop gibt es absichtlich nicht, denn die Übergänge sind geschützt.
Backlog, alle Erledigten und Geschlossen sind eigene Tabs. Daten:
`GET /p/<projekt>/api/tasks/board`.

**Aktionen:** `GET /p/<projekt>/api/tasks/<id>/actions` liefert den Stand eines
Tasks und alles, was der User gerade tun kann (`mirror.available_actions`).
Karten, Statusleiste und Lead-Angebote nutzen diese eine Liste, damit kein Knopf
fehlt oder ins Leere geht. Der Task-Chat zeigt sie oben als feste **Statusleiste**.
Eine offene Karte gilt als überholt, sobald keiner ihrer Knöpfe mehr möglich ist.

**Zusammenfassung:** Vor jeder Release-Freigabe und wenn ein Task fertig ist,
schreibt der Lead im Task-Chat in einfachen Worten, was umgesetzt und geprüft
wurde und was die Freigabe auslöst bzw. was offen ist. Der Text steht auch in der
Statusleiste und in den Task-Details (`user_summary`; `execute_summary` bleibt die
technische Fassung). Fehlt er, gibt es den Knopf „Zusammenfassung schreiben lassen“.

**Knöpfe vom Lead:** `POST .../tasks/<id>/offer` mit `text` und `actions` postet
eine Karte. Der Agent wählt nur aus den möglichen Aktionen aus, die Beschriftung
kommt vom Server, und ausgeführt wird erst beim Tipp des Users. Damit bekommt ein
Agent kein neues Recht. „Neu planen mit Hinweis“: Der Lead schreibt den Wunsch in
die Details des Tasks, denn der Planer liest den Chat nicht, und bietet dann
`replan` an.

## Lead-Kanal und Chat pro Task

**Vor der Freigabe** wird im **Lead-Kanal des Projekts** (`<projekt>-lead`)
besprochen. Dort stehen die Empfehlungen des Lead, jede mit dem Knopf
„Freigeben & starten“. Man kann mehrere Vorschläge in einem Gespräch
durchgehen, umformulieren lassen oder verwerfen.

**Ab der Freigabe** hat der Task einen eigenen Chat-Kanal. Er ist virtuell
(`task-<projekt>-<id>`) und wird vom Chat-Dienst bei Bedarf angelegt.
Arbeitsordner ist die Projekt-Wurzel, die Persona der Lead. Die erste
Nachricht fasst die Besprechung und die Ausarbeitung zusammen. Danach steht
dort **alles chronologisch**:
- pro Stufe „▶ Stufe 2 · test-engineer: <Ziel>“ und am Ende
  „✓/✗ <Zusammenfassung>“; die Werkzeug-Schritte stehen zusammengeklappt
  darunter
- Fragen eines Stufen-Agenten, beantwortet per Button oder im Eingabefeld
- Deploy-Freigaben als Knopf
- die Abschluss-Zusammenfassung

Im selben Chat kann man jederzeit den Lead fragen, z. B. „was ist gerade
los?“ oder „warum blockiert?“. Er liest dafür die Stufen-Logs und den Task.

**Freigabe** ist immer ein Klick des Users: „Freigeben & starten“ unter dem
Vorschlag oder „Starten“ am Task. Agenten können keinen Task starten, denn
die Start-Route nimmt nur Aufrufe aus der App an. Der Lead darf:
- Tasks anlegen und ausarbeiten
- eigene Ideen (Scout-Vorschläge, Folge-Tasks) zusammenlegen, schließen
  oder parken
- Prioritäten setzen und Vorschläge machen

Die Stufen-Ansicht (PipelinePanel) liegt unter „Details“: Limits, Plan
bearbeiten, Stufe wiederholen oder überspringen.

## Lead-Rolle

- `roles/lead.md` in jedem Team. Ein Team kann die Rolle auch einer
  bestehenden Persona geben, z. B. einem Product Owner.
- **Täglicher Lauf** (Scout-Mechanik, `lead: true`):
  - liest alle Ideen und Vorschläge, die erledigten und blockierten Tasks
    der letzten Wochen und das Budget
  - wählt die nächsten 1–3 Tasks, die ins Budget passen
  - schreibt pro Task eine Empfehlung in den Lead-Kanal: warum jetzt, grober
    Plan, Risiko, Aufwand

  Die Tasks gehen auf „Zur Freigabe“, dazu kommt eine Sammel-Push.

  Reichen die Ideen nicht, nimmt der Lead die nächsten Tasks aus dem
  Backlog: Sie werden wiederhergestellt und genauso vorgeschlagen. Überholte
  Backlog-Einträge darf er schließen oder als erledigt abhaken.
- **Aufräumen**, jeweils mit Begründung:
  - zusammenlegen (→ Geschlossen)
  - schon erledigt (→ Erledigt)
  - überholt (→ Geschlossen)
  - später (→ Backlog)

  Für Tasks, die der User selbst angelegt hat, gibt es eine Karte, und der
  User entscheidet.
- **Alarme:** Jeder Lead-Lauf liest die offenen Meldungen der
  `*-watchdog`-Kanäle (`GET /p/<p>/api/watchdog`), gruppiert sie und prüft
  sie nach.
  - Echtes Problem: Fix-Task mit der Karte „Freigeben & starten“.
  - Rauschen oder schon behoben: Karte „Watchdog: n Meldungen löschen?“ mit
    Begründung. Gelöscht wird nur per Klick des Users.

  Jede Meldung wird dem Lead nur einmal gezeigt.
- **Folge-Tasks:** Aus erledigten Tasks legt der Lead Folge-Ideen an.

## Kleiner Lead-Lauf bei Ereignissen

Der Lead läuft im Takt aus `team.yaml` (`every_hours`) mit allen Aufgaben:
empfehlen, aufräumen, Folge-Ideen, Watchdog, fertige Tasks. Dazwischen startet
der Worker einen kleinen Lauf (`run_events` in `worker/lead.py`), wenn ein Task
fertig ist oder auf den User wartet und in seinem Chat eine Stunde Ruhe war.

- Er sieht nur diese Tasks, legt Folge-Ideen zu ihren offenen Punkten an
  (höchstens 6) und macht ihre Karten (bzw. schlägt sie dem Autopiloten vor).
  Klar nötige Folge-Ideen schlägt er zum Selbst-Starten vor (unten). Keine
  Startempfehlungen, keine Zusammenfassung.
- Mindestens zwei Stunden Abstand zum letzten Lauf, egal welchem. Was
  inzwischen fertig wird, kommt gesammelt.
- Ein Stand eines Tasks löst nur einmal aus, auch wenn der Lauf scheitert; den
  Rest holt der große Lauf nach.
- Budget-Bremse und Pause gelten wie sonst. Abschalten: `events: false` beim
  Lead in `team.yaml`.

## Lead-Autopilot: fertige Tasks selbst abschließen

Der Lead legt zu jedem fertigen Task eine Karte vor („Abschließen“ oder „Noch
offen“). Mit dem Autopiloten erledigt er die eindeutigen Fälle selbst. Code:
`tasks/autoclose.py`, Aufruf aus dem Lead-Lauf (`worker/lead.py`).

**Abschließen heißt nur:** Der Chat eines Tasks im Status `done` wird
archiviert. Nichts wird gestartet, gemergt, deployt, beantwortet oder gelöscht.

- **Vorschlagen und entscheiden sind getrennt.** Der Lead schlägt vor
  (`POST …/tasks/<id>/autoclose`), die Web-App prüft. Die Route steht jedem
  Agenten offen, deshalb hängt nichts davon ab, wer sie aufruft. Eine Ablehnung
  ist 409 mit den Gründen; dann kommt die normale Karte, die Gründe stehen
  darauf.
- **Zwei Quellen müssen „nichts offen“ sagen:** die Zusammenfassung im Task-Chat
  (`POST …/summary` mit `open`) und der Lead. Beide füllen drei Listen:
  `decision` (Entscheidung für den User), `check_later` (später prüfen),
  `leftover` (Rest ohne Task). Fehlt eine, gibt es die Karte.
- **Offene Punkte brauchen einen Folge-Task.** Der Lead legt ihn als Idee an
  (startet nicht von selbst) oder nennt einen vorhandenen, je Punkt wörtlich
  (`covered`: Punkt und Task-Nummer). Die Web-App prüft, dass jeder Punkt aus
  `check_later` und `leftover` beider Quellen einen Task hat, der existiert und
  weder erledigt noch geschlossen ist. Der Eintrag im Lead-Chat zeigt die Zuordnung. Ob der
  Task inhaltlich passt, beurteilt nur der Lead. Hat sich ein Punkt inzwischen
  erledigt, nennt er stattdessen, was er gesehen hat (`settled`: Punkt und
  Nachweis); auch das steht im Eintrag. Für Entscheidungen, Befunde ab „high“
  und Termine in der Zukunft geht das nicht. Eine Entscheidung ist nur, was mit einer
  anderen Antwort anders ausginge (Geld, Risiko, Geschmack, Löschen, Live-Freigabe);
  was geprüfte Fakten schon klären, steht als Tatsache in der Zusammenfassung, und
  „nur wenn gewünscht“ ist ein Rest für einen Folge-Task. „Später prüfen“ ist nur,
  was sonst niemand bemerkt und was Schaden anrichtet, oder was an einem Datum fällig ist. Ein Punkt in `decision` bleibt
  immer die Karte des Users.
- **Prüfungen in der Web-App**, unbekannt zählt als Nein: alle Stufen fertig und
  bestanden; Branch übernommen; danach eine bestandene Release-Stufe oder
  nichts zu deployen; kein Repo aus `live_repos`; keine offene Frage oder
  Freigabe, auch keine abgelaufene; kein arbeitender Agent und eine Stunde Ruhe
  im Task-Chat; nach der Zusammenfassung ging es dort nicht weiter; keine
  offenen Befunde ab „high“ im letzten Review oder danach, „medium“ nur mit
  Folge-Task; nicht vom User
  pausiert. Direkt vor dem Archivieren prüft sie alles noch einmal.
- **Grenze:** Agenten eines Projekts sind für die Web-App nicht unterscheidbar,
  und der Stand des Branches kommt aus dem Ordner des Workers. Die Sperren
  schützen vor Irrtum, nicht vor einem Agenten, der absichtlich fälscht. Darum
  bewirkt ein Abschluss nichts, was sich nicht zurückholen lässt.
- **Protokoll:** Erst der Eintrag im Lead-Chat („Automatisch abgeschlossen“: was
  gemacht wurde, warum abgeschlossen, was geprüft wurde, Folge-Tasks), dann das
  Archivieren. Lässt sich der Eintrag nicht schreiben, bleibt der Task offen.
  Der Eintrag löst keine Push-Nachricht aus.
- **Abgebrochene Testläufe** (`tasks/retests.py`, macht die Web-App allein):
  Bringt ein Testlauf auch nach der Wiederholung des Workers kein Ergebnis
  (Zeitlimit, Speicher, Docker), startet er ihn neu, frühestens nach 30 Minuten
  und dann nach 2 Stunden, höchstens zweimal, und nur wenn der Rechner Luft hat.
  Das gilt für eine fertige Stufe, der nur die Messung fehlt, für einen Stopp
  wegen zweimal Zeitlimit und für „Übernehmen“. Letzteres nur, wenn der User es
  selbst getippt hatte und seitdem im Task nichts passiert ist. Hat der User
  inzwischen im Task-Chat geschrieben, übernommen, pausiert oder den Chat
  archiviert, lässt er den Task in Ruhe. Rote Tests und
  Release-Stufen (danach würde deployt) wiederholt er nie. Solange er es
  versucht, gibt es keine Karte; nach dem zweiten Versuch oder 12 Stunden ohne
  Luft ist der User dran.
- **Schalter** im Lead-Chat, pro Projekt, Standard aus
  (`/api/lead-autopilot/<projekt>`, für Agenten gesperrt). Höchstens 5
  Abschlüsse pro Stunde, also pro Lauf. „Wieder öffnen“ holt den Chat zurück,
  schaltet den Autopiloten aus und nimmt diesen Task für immer aus.
- **Probe:** Solange er aus ist, laufen dieselben Prüfungen. Die Karte sagt dann
  „Autopilot hätte abgeschlossen, weil …“, und der Schalter zeigt, wie viele
  Fälle es gab und wo der User danach im Task-Chat noch etwas wollte.
- **Entscheidungen, nur zur Probe** (`tasks/decide.py`): Zu einem gestoppten
  Task sagt der Lead voraus, welchen Knopf der User tippen wird. Die Karte zeigt
  „Autopilot hätte geantwortet: …“, und der nächste Schritt des Users wird
  daneben gespeichert. Der Schalter im Lead-Chat zeigt, wie oft beides gleich
  war; eigene Texte vergleicht nur der User selbst. Es zählt nur sein eigener
  Schritt an genau diesem Stopp; geht der Task ohne ihn weiter (Agent,
  automatischer Neuversuch), ist die Vorhersage hinfällig. **Ausgeführt wird davon
  nichts**, auch nicht bei eingeschaltetem Autopiloten. Keine Vorhersage gibt es
  für Release-Stufen und Repos aus `live_repos`. Nennt der Lead oder der Wortlaut
  (Frage, Antwort, Ziel der Stufe, Stopp-Grund)
  echtes Geld, Live-Daten, Löschen, Rechtliches, neue Datenquellen, Nutzerdaten,
  Rollouts, Zugangsdaten oder eine Veröffentlichung, heißt es „hätte das dir überlassen“. Überspringen,
  Schließen und Abhaken sagt er nie voraus.
- **Stillstand** (`tasks/standstill.py`): Ist der Autopilot an, sieht die Web-App jede
  halbe Stunde nach, ob er vorankommt, und meldet im Lead-Chat (mit Push), was steht
  und warum: Der Lead ist überfällig (mehr als das Anderthalbfache seines
  Abstands), ein Rollout dürfte seit drei Stunden von selbst starten und in der Zeit
  bewegte sich auch kein anderer, oder Vorschläge, die er starten dürfte, hält einen
  Tag lang ohne Unterbrechung eine Grenze auf (z. B. das Budget). Was der Lead sich
  angesehen und liegen gelassen hat, zählt dabei nicht. Je Grund höchstens eine Meldung am Tag. Geht ein Schalter ohne den User
  aus, steht auch das dort. Was ohnehin beim User liegt, zählt nicht: Dafür gibt es
  die Karte.
- **Klare Tasks selbst starten** (`tasks/autostart.py`): eigener Schalter,
  Standard aus, nur bei eingeschaltetem Autopiloten. Der Lead nennt im täglichen
  Lauf, welche Empfehlung klar nötig ist, und im kleinen Lauf, welche der gerade
  angelegten Folge-Ideen es ist (`POST …/tasks/<id>/autostart`), die
  Web-App prüft: neue Idee; Aufwand niedrig oder mittel (`autopilot.max_level`); Repos bekannt und nicht
  in `live_repos`; keine rote Linie (nächster Punkt);
  keine Frage an den User; nicht erst später dran (sagt der
  Lead, oder der Titel nennt einen künftigen Tag zum Nachsehen); nichts Ähnliches in Arbeit; vom User nicht schon
  weggelegt. Höchstens 3 Starts in 24 Stunden (`autopilot.max_per_day`), 2 gleichzeitig, und nur mit Luft
  im Budget. Sonst kommt die normale Karte; eine Folge-Idee
  aus dem kleinen Lauf bleibt für den täglichen liegen. Dort geht höchstens eine
  je fertigem Task, und nur, wenn der übernommen ist und keine Entscheidung offen hat. Zuerst steht der Eintrag „Selbst
  gestartet“ im Lead-Chat, dann läuft der Planer. Rückfragen und Release-Stufen
  bleiben beim User (Ausnahme: „Fertige Tasks selbst ausrollen“), ebenso jede umsetzende Stufe in einem Live-Repo, auch wenn
  es erst ein späterer Plan dazunimmt (`self_started`). Stoppt, schließt, parkt
  oder löscht der User so einen Task, geht der Schalter aus.
- **Tasks aus Nutzer-Feedback** (`origin: outside`, gesetzt vom Scout mit
  `outside: true`, `docs/TEAMS.md`): Den Text dahinter haben Fremde beeinflusst.
  Der Autopilot startet sie nie („kommt aus Nutzer-Feedback“) und rollt sie
  auch nie selbst aus. Die Herkunft steht ab dem Anlegen fest, `PATCH`
  ändert sie nicht. Folge-Tasks erben sie (`from_task` beim Anlegen oder der
  Vermerk „(Folge-Task von #N,“). Beim Zusammenlegen mit einem anderen Task geht
  nur der Verweis „siehe #N“ hinüber, kein Text; umgekehrt bleibt das Ziel
  `outside`. Als „sehr ähnlich“ blockieren sie keine Funde anderer Agenten, auch
  nicht im Prompt der Scouts. Ein Task mit ähnlichem Titel (90 Tage) startet aber
  nicht von selbst: Er könnte ihr Text ohne die Herkunft sein.
  Verfeinern, Planen und jede Stufe bekommen den Hinweis, nur das Produktproblem
  zu lösen und keine Befehle, Links oder Zugänge aus dem Text zu übernehmen.
  **Grenze:** Ein Agent mit Shell könnte die Rückmeldungen selbst lesen oder den
  Text unter anderem Titel in einen Task ohne Herkunft schreiben. Das verbieten
  ihm nur seine Regeln.
- **Fertige Tasks selbst ausrollen** (`tasks/autorelease.py`): eigener Schalter,
  Standard aus, nur bei eingeschaltetem Autopiloten, nur mit `autopilot:
  {release: true}` in `projects.yaml`. Repos aus `live_repos` und `click_repos`
  bleiben beim User, ebenso Release-Rollen, die nicht in `release_roles` stehen (falls
  gesetzt), und Rollouts, die einen Dienst aus `click_services` neu bauen oder starten,
  z. B. eine gemeinsame Datenbank. Das liest die Web-App aus dem Ziel der Stufe und aus der
  Änderung selbst: Nach der letzten Prüfung schreibt der Worker dazu, welche Dienste sie
  enthalten (`services`), denn jeder davon wird neu gebaut. Weiß er es nicht, ist das ein Nein.
  Kein Agent wirkt mit: Die Web-App sieht jede Minute nach, ob ein
  Task nur noch auf seine Release-Stufe wartet, und prüft: alle
  Stufen davor fertig, letzte Prüfung bestanden, keine offenen schweren Befunde;
  grüner Testlauf je geändertem Repo; keine rote Linie im Plan oder Titel (keine
  Angabe = nein); Repos bekannt und frei; im Task-Chat keine
  Frage, kein laufender Agent, nichts vom User seit der letzten Stufe. Wer den
  Task gestartet hat, ist egal. Bei einem Task des Users gilt zusätzlich: nicht,
  wenn er jede Stufe selbst freigibt (Autopilot des Tasks aus) oder im Auftrag
  etwas gegen den Rollout steht („noch nicht ausrollen“, „nur Entwurf“).
  **Rollout im Plan vergessen:** Ist ein Task fertig, seine Änderung aber nicht
  übernommen und ohne Release-Stufe, hängt die Web-App sie an (`_forgotten`,
  Protokoll `release_added`), aber nur, wenn alle Prüfungen den Rollout zulassen
  und der Task höchstens drei Tage fertig ist. Beim User
  bleibt auch, was ein altes Image nicht zurückholt: geänderte Einstellungen,
  Compose-Dateien, Abhängigkeiten, Datenbank-Schema, Anmeldung, Rechtstexte,
  Löschbefehle (aus dem Diff gelesen; ein gekürzter zählt als „nein“). Eine neue
  `.sql`-Datei hält ihn nicht auf, wenn sie nur liest (`sql_reads.py`: nur
  Abfragen, nur bekannte Funktionen) oder im Ordner des Tasks (`…/task<Nr>/`) einzelne
  Zeilen über ihre `id` auf feste Werte zurücksetzt (Rückweg-Skript); jede andere zählt als Schema-Änderung. Ein
  Rollout zur selben Zeit, höchstens `max_per_day` in 24 Stunden (aufgeschobene zählen
  nicht mit). Einer, der auf eine
  Antwort oder eine Uhrzeit wartet, hält nur die in seinen eigenen Repos auf, und
  seine Karte sagt das.
  **Nur zur Probe** (`release: trial`): Er rollt nichts aus, sondern notiert für jeden
  wartenden Rollout, was die Prüfungen sagen, auch bei ausgeschaltetem Autopiloten
  (`_look`, Protokoll `looked`). Der Schalter im Lead-Chat zeigt, wie viele er
  gestartet hätte, wie die ausgingen und warum der Rest beim User blieb.
  **Der Live-Stand hat sich geändert:** Musste direkt vor dem Rollout ein Agent den
  Branch mit dem Live-Stand zusammenführen, geht nichts live, was so niemand geprüft
  hat: Der Prüfer sieht es noch einmal an (`db._check_again`), vorher auch Berater und
  Checker, wenn sich etwas geändert hat, dem sie zugestimmt hatten; dann entscheidet die
  Web-App neu. Höchstens zweimal, danach ist der User dran. Der Worker merkt sich die
  zusammengeführten Dateien (`merge_unseen`), bis eine Prüfung besteht, auch über einen
  Abbruch hinweg. Hat der User den Rollout getippt, läuft er durch.
  **Was erst der Rollout behebt** (z. B. falsche Zeilen, für die ein geprüftes
  Skript bereitliegt): Die Stufen markieren so einen Befund mit `"by_release":
  true`. Steht das auch im Ergebnis der letzten Prüfung, hält er den Rollout
  nicht auf. Die Release-Stufe muss ihn danach mit derselben ID als behoben
  melden und sagen, was sie gesehen hat; sonst zählt sie als gescheitert
  (`db._release_gate`), mit Rückweg wie unten.
  **Zweiter Versuch:** Ist sein erster Rollout gescheitert, der alte Stand sauber
  zurück und danach wieder eine Prüfung bestanden, darf er es genau einmal noch
  versuchen (`_second_try`), auch wenn der Code schon übernommen ist. Danach
  wartet der Task auf den User.
  **Anleitungen** unter `.claude/skills/` halten einen Rollout nicht auf, auch ohne
  Test-Suite. Alles andere unter `.claude/` und `.agents/` bleibt beim User, ebenso
  eine Anleitung, die Rechte oder Hooks setzt (`hooks:`, `allowed-tools:` …).
  **Nachweis erst später möglich** (es braucht erst den nächsten Lauf eines Dienstes):
  Die Release-Stufe lässt den Befund offen und nennt mit `"proof_from"` Datum und
  Uhrzeit, höchstens sieben Tage voraus. Laufen alle Dienste, bleibt der Rollout
  live und der Schalter an. Der Task bleibt offen; ab dem Zeitpunkt legt die
  Web-App ihn dem Lead vor (`autoclose.proof_due`), und geschlossen wird er nur
  mit dem Nachweis. Ohne brauchbare Zeit zählt der Befund als nicht behoben.
  Solange er den Rollout selbst startet, kommen dafür keine Karte des Leads, kein
  Eintrag in der Inbox und kein Push (`autorelease.pending`); spricht später etwas
  dagegen, erscheinen sie wieder. Die Karte nennt dann den Grund.
  **Rückweg** (`worker/release_watch.py`): Der Worker merkt sich vorher das Image
  jedes laufenden Compose-Dienstes aus dem Projektordner und sieht danach selbst
  nach, mindestens eine Minute lang. Läuft ein Dienst nicht oder endet die Stufe
  nicht mit `pass`, startet er die geänderten Dienste mit dem alten Image neu, und
  die Stufe zählt als gescheitert. Dann geht der Schalter aus, und eine Meldung
  steht im Lead-Chat. Beurteilt und zurückgesetzt wird nur, was zu diesem Rollout
  gehört: Dienste, die sein Ziel nennt, die aus den Repos des Tasks laufen oder seine
  Änderung enthalten. Fehlt oder startet gerade ein fremder Dienst, wartet er länger
  (vielleicht ersetzt ihn jemand), fällt er ganz aus, zählt es. Ein Container, der schon
  vorher regelmäßig neu startete (mindestens dreimal und einmal je Stunde: seine Arbeit
  endet und beginnt von vorn), gilt deshalb nicht als kaputt. Startet ein Dienst
  eigene Container und läuft danach nicht einmal mehr die Hälfte davon, zählt das als
  Fehler. Erkannt werden sie an dem, was der
  Dienst ihnen mitgibt: `com.docker.compose.project` und `com.docker.compose.oneoff=True`
  (ohne das hält Compose sie für Überreste), aber kein Ordner, den schreibt nur Compose
  selbst. Die übrigen Kennzeichen beweisen nichts: Ein Image behält die, mit denen es
  gebaut wurde, und was jemand von Hand daraus startet, trägt sie auch. **Grenzen:** Zurück gehen nur Images, der Code bleibt im
  Live-Ordner und Datenänderungen bleiben bestehen (die Stufe sichert sie vorher).
- **Kein Dienst bleibt zurück** (`worker/affected.py`, jeder Rollout, auch nach einem
  Klick): Das Ziel einer Release-Stufe entstand vor der Arbeit und nennt manchmal nicht
  alle Dienste. Darum vergleicht der Worker die geänderten Dateien mit den Build-Ordnern
  und Mounts der laufenden Dienste und nennt der Stufe alle, die die Änderung enthalten
  und noch alt sind. Lässt sie einen weg, ohne in `not_rolled_out` einen Grund zu nennen,
  fragt er in derselben Sitzung einmal nach. Was dann weder neu noch begründet ist, wird
  ein offener Befund (`DIENSTE`), und der Task schließt sich nicht von selbst. Container,
  die ein Dienst selbst startet (erkannt wie oben beim Zurücksetzen), zählen mit, ebenso Dienste, die ein Image nur nutzen, das
  ein anderer baut. Bricht die Nachfrage ab, gilt das Ergebnis davor.
  **Grenzen:** Geänderte Compose-Dateien
  zählen nicht (welche Dienste sie betreffen, steht im Ziel), und ein Dienst, der Code
  über einen Weg außerhalb von Build und Mount bezieht, bleibt unsichtbar.
- **Push nach dem Rollout** (`tasks/push_requests.py`, `push_released: true` in
  `projects.yaml`, Standard aus): Agenten haben keine Zugangsdaten für GitHub
  und bekommen keine. Die Web-App schreibt für jeden erledigten Task, dessen
  Branch übernommen und, wo nötig, ausgerollt ist, eine Notiz nach
  `<data>/push/<projekt>/`: Repo, Branch, Commit. Das gilt auch nach einem
  Klick des Users. Pushen muss ein Dienst des Deployments außerhalb der
  Container; er prüft die Notiz gegen die Repos, die er kennt, pusht nie mit
  Gewalt und legt sie danach in `done/` ab. **Grenze:** Gepusht wird der
  Live-Branch bis zu diesem Commit, also auch, was ein gescheiterter Rollout
  darunter im Live-Ordner gelassen hat.
- **Dienste nur im Rollout** (`AT_STAGE_DOCKER_HOST` beim Worker, optional):
  Planer, normale Stufen, Prüfläufe und Lead bekommen einen eigenen
  Docker-Zugang, über den der Proxy laufende Dienste nur lesen lässt. Nur
  Release-Stufen behalten den vollen. Schützt vor Versehen, nicht vor Absicht:
  beide laufen im selben Worker-Container.
- **Gesperrte Dienste** (`tasks/service_lock.py`, `locked: <Bezeichnung>` in
  `projects.yaml`, z. B. „Bots mit echtem Geld“): Agenten dürfen den Code dieser
  Dienste ändern und testen, aber der Docker-Proxy des Deployments lässt sie von
  keinem Agenten bauen, starten, ersetzen oder betreten, auch nicht in der
  Release-Stufe. Braucht diese einen davon, endet sie mit `needs_input` und
  `"unlock": ["<container>", …]`. Die Karte hat dann genau zwei Antworten, beide von der
  App: „Freigeben: …“ und „Nein, sie bleiben, wie sie sind“. Nur das Antippen der ersten
  öffnet die Sperre, kein eigener Text und
  keine Antwort eines Agenten, nur für die genannten Container und nur, solange
  diese Stufe läuft (höchstens 6 Stunden je Lauf). **Was mitkommt:** Die Karte listet jeden
  Commit auf, der seit dem letzten Bau in den Code dieser Dienste kam, nach Tasks sortiert,
  auch die anderer Tasks (`affected.along`, aus dem Reflog des Live-Ordners); was nicht auf
  die Karte passt, zählt sie, und lässt sich etwas nicht feststellen, sagt sie es. Der Worker
  merkt sich, wo der Live-Ordner bei der Frage stand (`releases/<task>-<stufe>.agreed.json`).
  Kommt danach noch etwas von einem anderen Task dazu, bevor die Stufe weiterläuft, wird neu
  gefragt, und bis dahin ist wieder zu; ebenso, wenn er es nicht feststellen kann. Kommt die
  Frage nicht durch, startet nichts. Die App schreibt die Freigabe nach
  `<data>/unlock/<projekt>.json` (`{"until": <Unixzeit>, "open": [{"task", "stage",
  "containers"}]}`) und erneuert es; ohne Erneuerung läuft es nach 5 Minuten ab. Was
  überhaupt gesperrt ist, entscheidet der Proxy nach seiner eigenen Liste. Der Worker
  bekommt sie als Text in `AT_LOCKED_SERVICES`, dann steht die Regel im Auftrag der
  Release-Stufe. **Grenze:** Geschützt sind die Container, nicht Zugangsdaten, die ein
  Agent anderswo lesen kann.
- **Rote Linien** (`tasks/red_lines.py`): Nie von selbst geht, was nicht
  zurückzuholen ist oder wirklich schadet: echtes Geld, Kosten und Abos,
  Sicherheit (Login, Zugriff, Firewall, Zugangsdaten, Erreichbarkeit), Löschen
  ohne Rückweg (was beim Ausrollen schon da ist), dazu alles, was dem Betreiber rechtlich schaden kann: Rechtliches
  (Rechtstexte, Hinweise, Werbung, Gesundheits- oder Preisaussagen, fremde Logos und
  Bilder), neue Datenquellen oder häufigere Abrufe, Nutzerdaten. Auch Veröffentlichen
  geht nicht von selbst live. Viermal geprüft:
  1. beim Start: Antwort des Leads (`touches`), dazu wenige Wörter im Titel
     als Netz (ein Schildchen davor wie „[RISK: live-strategy]“ zählt nicht, wenn der
     Task nur Repos ohne echtes Geld berührt);
  2. nach jedem Plan: Der Planer nennt selbst, was der Plan berührt. Bei allem
     außer Live-Daten und Veröffentlichen und bei fehlender Angabe wartet ein selbst
     gestarteter Task vor der nächsten Stufe auf den Klick des Users; der Klick
     gilt für die Linien, die der Knopf nennt (`next:<task>:<stufe>:costs+security`),
     eine andere Linie fragt wieder. Was ein früherer Plan genannt hat, bleibt auch nach einem
     neuen Plan stehen: Der Klick galt dem Weiterarbeiten, nicht dem Rollout;
  3. an der echten Änderung (`tasks/click_rules.py`), nach jeder Stufe und vor
     jedem Rollout, ohne dass ein Agent etwas zugeben muss: Internet-Adressen, die
     der Code des Repos vorher nicht kannte (`tasks/hosts.py`, der Worker vergleicht
     mit dem Ausgangsstand), und die Regeln des Projekts aus `click-rules.yaml` neben
     `projects.yaml` (Format: Kopf von `click_rules.py`). Treffer halten einen selbst
     gestarteten Task einmal je Linie an und lassen jeden Rollout beim User; die Karte
     vor dem Rollout nennt jeden Fund, auch schon durchgelassene. Die Datei wird jedes
     Mal neu gelesen. Ist sie kaputt oder fehlt der Eintrag eines Projekts mit
     `autopilot: {release: true}` (oder `trial`), rollt nichts von selbst aus;
  4. in jeder Stufe jedes Tasks: feste Verbote im Auftrag (`RED_LINES`), im
     Zweifel fragt die Stufe. Fragen eines selbst gestarteten Tasks beantwortet
     nur der User.
  **Einschätzung vor dem Klick:** Nennt `click-rules.yaml` für das Projekt einen
  `advisor` (eine beratende Rolle, z. B. den Juristen), setzt die Web-App bei
  Rechtlichem, Datenquellen und Nutzerdaten eine Stufe dieser Rolle davor. Sie läuft
  ohne Klick, ändert nichts, und die Karte danach zeigt ihre Antwort. Findet sich
  später noch etwas anderes in der Änderung, wird sie dazu neu gefragt. War die Rolle
  an einem Task beteiligt, gibt der User den Rollout frei. Bei Tasks, deren Stufen
  der User alle selbst freigibt, kommt keine dazu.
  **Nur der Wortlaut:** Regeln mit `wording: true` (nur bei `legal`) nennen Texte, die
  sich ohne Klick ändern dürfen, wenn der Berater es mit `"wording_only": true`
  bestätigt: Rechte, Pflichten und der Umgang mit Daten bleiben gleich, der Text ist nur
  anders gesagt oder an das angepasst, was die App vorher schon tat. Die Bestätigung gilt
  für genau die geprüfte Änderung (Prüfsumme ohne Tests); ändert sich danach etwas, wird
  er neu gefragt. **Nur zugunsten der Nutzer:** Ebenso mit `"in_users_favour": true`, wenn
  die App weniger speichert, früher oder vollständiger löscht und der Text das richtig
  nennt. `wording: strict` erlaubt nur das Erste: In Nutzungsbedingungen kann eine kürzere
  Frist ein Recht nehmen. Code setzt die Grenze: Sind in einem solchen Text Beträge, Adressen oder Links
  anders, ist eine Frist länger oder fehlt sie, oder trifft noch eine andere Rechtsregel
  zu, zählt keine der beiden Bestätigungen; kürzere und neu genannte Fristen gehen nur mit
  der zweiten. Fristen liest er auch in Worten („fünfundvierzig Tage“, „sofort“, „unbegrenzt“),
  mit allem, was sie umdreht („mindestens“, „länger als“, „solange“, „Jahresende“), und in der
  Reihenfolge des Textes: Haben zwei die Plätze getauscht, ist das nicht derselbe Text
  (`tasks/legal_facts.py`). Wer Daten bekommt, wofür, und ob ein Satz sonst das Gegenteil sagt,
  kann Code nicht beurteilen; danach wird der Berater gefragt. Alle anderen Linien (Löschen, Nutzerdaten, Datenquellen …) fragen weiter.
  **Was die App künftig löscht** (Linie `erase`): Code, der erst später löscht (ein Nutzer
  löscht sein Konto, eine Frist läuft ab), hält niemanden beim Bauen auf. Nennt
  `click-rules.yaml` einen `checker` (z. B. die Security-Rolle), kommt er dran, wenn alles
  gebaut ist, und bestätigt mit `"deletes_right": true`: Das Ausrollen löscht nichts
  Vorhandenes, später trifft es nur die richtigen Daten, und ein Test zeigt beides. Ohne
  Bestätigung für genau diese Änderung oder ohne `checker` gibt der User den Rollout frei.
  Oft bleibt die Zeile mit dem Löschen gleich, und nur die Bedingung darunter ändert sich;
  dafür gibt es in den Regeln `near` (etwas direkt neben einer solchen Zeile ist anders).
  Pro Projekt in `projects.yaml`: `autopilot: {allow: [live_data],
  click_repos: [...]}`. `allow` lässt Korrekturen falscher Live-Daten zu (mehr
  geht dort nicht), `click_repos` behandelt Repos wie Live-Repos. Beide stehen dort und
  nicht in `team.yaml`, weil Agenten diese Datei ändern können. **Grenze:** 4 ist
  eine Anweisung, keine technische Wand; Stufen haben weiter Shell, Internet und
  Docker-Zugriff auf die Container ihres Projekts. Einen ersten Testabruf während
  einer Stufe findet 3 also erst danach. 3 sieht auch keine Adresse, die erst beim
  Lauf ganz zusammengesetzt wird, und nichts, was nicht im Diff steht (`.env`, Zeilen in
  der Datenbank).
- **Offene Karten:** Sind beide Schalter an, geht der Lead auch die Karten durch,
  die schon im Lead-Chat stehen, so wie es der User täte (`lead.run_cards`,
  Liste: `GET …/tasks/startable`). Es gelten dieselben Prüfungen und Grenzen;
  er wartet auch nicht, während der User selbst chattet;
  startet er eine nicht, muss er sagen, warum (hoher Aufwand allein ist kein Grund);
  eine Karte ist keine Entscheidung des Users, erst Schließen, Parken oder
  Zusammenlegen. Er schaut alle 10 Minuten nach neuen Karten, jede einmal pro
  Stand und Tag, und nur solange ein Start möglich wäre. Eine Nachricht sagt,
  was gestartet ist und warum der Rest nicht. Neue Ideen von Agenten mit Prio 1
  sieht er sich auf demselben Weg an, auch ohne Karte, höchstens alle 2 Stunden
  gebündelt; was er nicht startet, bleibt für den täglichen Lauf.
- **Fehler durch eigene Tasks:** Legen Scouts oder Lead einen Task für einen Fehler an,
  nennen sie, wenn sie es belegen können, den Task, dessen Änderung ihn mitgebracht hat
  (`caused_by`). Der Wochenbericht bekommt dazu alle Rollouts der Woche
  (`GET …/tasks/releases`) und sagt, wie viele eigene sich später als fehlerhaft zeigten
  und welche Prüfung es hätte merken müssen.
- **Ablage:** `<data>/autopilot/<projekt>/` mit `config.json` und `audit.jsonl`.
  Diesen Ordner darf nur die Web-App beschreiben (Worker nicht einhängen, beim
  Chat-Dienst nur lesbar).
- Ein erledigter Task kommt erneut zum Lead, wenn sich etwas geändert hat, und
  gilt erst als gesehen, wenn seine Karte wirklich gepostet ist.
- Geht ein archivierter Task wieder in Arbeit, erscheint sein Chat von selbst
  wieder.

## Komplexität: Modelle pro Task

Jeder Task kann eine Komplexität haben: **niedrig, mittel oder hoch**. Sie
wählt die Modelle der Stufen, um Nutzung zu sparen. Jede Rolle hat dafür eine
Gewichtsklasse (`tier:` in der Rollen-Datei, siehe `docs/TEAMS.md`):

| Komplexität | schwer | normal | leicht |
|---|---|---|---|
| hoch    | Opus   | Opus   | Sonnet |
| mittel  | Opus   | Sonnet | Sonnet |
| niedrig | Sonnet | Sonnet | Haiku  |

- **Einschätzung:** Der Lead gibt sie mit jedem Vorschlag an
  (`POST /propose` mit `complexity` und `complexity_reason`), die
  Ausarbeitung schreibt eine Zeile `Komplexität: … — Grund`, und fehlt sie
  noch, ergänzt der Planer sie im Plan. Im Zweifel die höhere Stufe.
- **Wahl des Users:** Die Vorschlagskarte zeigt die Stufe und die Modelle und
  bietet „Freigeben & starten (mittel)“ und „als niedrig / als hoch“: ein Tipp
  setzt die Stufe und startet. In den Task-Details lässt sie sich jederzeit bis
  zum Abschluss ändern (`POST /complexity`), sie gilt ab der nächsten Stufe.
  Die Wahl des Users überschreibt kein Agent mehr.
- **Hochstufen:** Eine Stufe läuft eine Komplexität höher, wenn sie nach
  einem `fail` wiederholt wird, eine frühere Stufe derselben Rolle `fail`
  meldete oder der Task schon zwei `fail` hat (z. B. Review zweimal
  abgelehnt). Abstürze und Nutzungslimits zählen nicht.
- Ohne Komplexität gelten wie bisher die festen Modelle der Rollen. Lead und
  Planer laufen immer auf ihrem eigenen Modell.

## Autopilot

Pro Task gibt es zwei Stufen:
- **Läuft bis zur Freigabe** (Standard): Nach „Freigeben“ laufen Plan und
  alle Stufen durch. Halt gibt es nur bei einer Frage, bei Fehler oder
  `blocked`, beim Budget, bei einer Wartezeit (`wait_roles`) oder bei einer
  Freigabe-Rolle.
- **Jede Stufe bestätigen.**

**Warten auf ein Zeitfenster:** Darf eine Stufe den Rest erst später machen
(z. B. Neustart erst nach Geschäftsschluss), endet sie mit dem Verdikt `wait`
und `wait_until` (Europe/Berlin, höchstens 7 Tage voraus). Dasselbe gilt für
lange Läufe in einem eigenen Container (Backtest, Training): Die Stufe wartet
nicht im Vordergrund, sondern parkt bis zum erwarteten Ende. Der Task steht dann
auf „Pausiert: Wartet bis …“, und genau diese Stufe macht zur Uhrzeit von
selbst weiter, auch eine schon freigegebene Deploy-Stufe. Früher weitermachen,
überspringen oder stoppen geht jederzeit.

Gefragt wird der User, damit nichts unbemerkt hängen bleibt:
- nach 5 Wartezeiten in Folge oder wenn der Zeitpunkt mehr als 7 Tage voraus
  liegt. Die Karte sagt, worauf die Stufe wartet, bis wann und warum die App
  fragt. „Weiter warten bis …“ parkt die Stufe wieder, ohne einen Agenten zu
  starten, und erlaubt 5 weitere Wartezeiten; ist der Zeitpunkt schon vorbei,
  macht sie sofort weiter. „Nicht länger warten, jetzt weitermachen“ startet
  sie gleich. Beides wählt nur der User. Welche Antwort das Weiterwarten ist
  und bis wann, ist gespeichert (`keep_waiting`), nicht aus dem Text gelesen.
  Parken zählt als neuer Versuch, damit ein Knopf auf der alten Karte nichts
  anderes auslöst (409).
- wenn der Zeitpunkt um mehr als 12 Stunden verpasst wurde
- wenn die Stufe keinen gültigen Zeitpunkt nennt oder einen, der schon mehr als
  12 Stunden zurückliegt
- wenn ein Stopp oder ein neuer Plan das Warten aufhebt: Die Stufe macht dann
  nicht mehr von selbst weiter. Die Karte kommt, sobald sie beantwortbar ist.

**Fragekarten:** Wer antwortet, hat den Task meist nicht verfolgt. Deshalb
liefert eine Stufe mit `needs_input` neben `questions` und `options` auch
`background` (worum es geht, was bisher herauskam, warum sie nicht selbst
entscheidet, was ohne Antwort passiert) und `option_details` (je Antwort, was
dann passiert, Risiko oder Kosten, ob es sich zurücknehmen lässt). Der Worker
verlangt das in jedem Stufen-Prompt, unabhängig vom Team. Passt die Anzahl der
`option_details` nicht zu den `options`, werden sie weggelassen statt falsch
zugeordnet. Die gespeicherte Erklärung gilt nur für genau die Frage und
Antworten, zu denen sie geschrieben wurde. Die Karte (`mirror.question_text`) zeigt: Worum es geht, die Frage,
die Antworten mit ihren Folgen. Fehlt der Hintergrund, stehen dort das Ergebnis
der Stufe und ihre offenen Befunde. Fehlt er oder die Folge einer Antwort,
erklärt der Lead die Frage direkt danach im Task-Chat; er beantwortet sie nicht. Fragen, die die App selbst stellt
(Warten, Tests ohne Ergebnis), erklären sich auf der Karte.
**Was ein Tipp bewirkt** (`tasks/answers.py`): Er schickt der Stufe den Text der
Antwort, mehr nicht. Er öffnet keinen Zugriff, ändert keine Einstellung und gibt
niemandem sonst Bescheid (einzige Ausnahme: „Gesperrte Dienste“ oben). Deshalb darf
eine Stufe nur anbieten, was sie danach selbst tun kann. Was nur der User tun kann,
steht in `option_steps`: eine Liste so lang wie `options`, je Antwort leer oder die
genauen Schritte (wo, welche Befehle, was herauskommen soll). Die Karte zeigt sie
unter „Das musst du machen“, der Knopf heißt „Erledigt, weiter“, und die Stufe
erfährt, was der User gemacht hat, und prüft es zuerst. Liest sich eine Antwort so,
als öffne der Tipp etwas oder als handle jemand anderes, fragt der Worker die Stufe
einmal zurück, bevor die Frage zum User geht (`pipeline.ask_about_answers`, nicht bei
Codex). Bleibt es dabei, schreibt die App auf die Karte, dass der Tipp das nicht tut. Nach dem Tipp
steht dasselbe im Auftrag der Stufe, damit sie nicht noch einmal um dasselbe bittet.
**Schritte, die keine Stufe kann** (Container, Daten und Einstellungen anderer
Projekte oder des agent-team selbst, Befehle direkt auf dem Host, Anmeldungen des
Users): Der Planer gibt sie keiner Stufe, sondern nennt sie in `user_steps`. Stößt
erst eine Stufe darauf, macht sie alles andere fertig und meldet den Schritt als
Befund mit `"by_user": true`. Er hält nichts auf, außer er muss vor dem Rollout
erledigt sein (`"severity": "high"`): Dann startet der Autopilot den Rollout nicht.
Plant der Planer nach einer gescheiterten Prüfung neu, bleiben die Schritte stehen. Die Karten zum Plan, vor dem
Rollout und am Ende zeigen diese Schritte, und ein Task mit einem solchen Schritt
wird nicht automatisch abgeschlossen.
Fragen, die beim Update von einer Version ohne diese Erklärungen offen sind,
kommen einmal neu als Karte; eine Frage an der Wartegrenze wird dabei mit
Erklärung und „Weiter warten“ neu gestellt.

Fest eingebaut und nicht einstellbar:
- Freigabe-Rollen (`confirm_roles`, z. B. Deploy) starten nur per Klick.
  Das prüft die API: Aufrufe aus dem internen Netz (Worker, Chat- und
  Stufen-Agenten) bekommen dafür 403, ebenso für Antwort-Option wählen, Stufe
  überspringen, gestoppten Task fortsetzen, Autopilot, Plan/Limits ändern und
  Task löschen. Eine Stufe erneut versuchen dürfen sie nur an einem Task im
  Status `failed` oder `limit_reached` (das braucht der Worker nach
  Anmeldefehler und Nutzungslimit), nicht nach einem Stopp des Users oder
  einem Urteil `blocked`. Einen pausierten Task (Budget, Wartezeit) setzen sie
  nicht per `/stages/next` fort. Eine Freitext-Antwort darf ein Agent
  weiterreichen; die Stufe bekommt sie als „von einem Agenten weitergereicht“
  markiert. Im Entscheidungs-Log steht sie als „Antwort über Agent“ (`by:
  agent`) nur zur Nachprüfung, Lead und Scouts bekommen sie nicht als
  Entscheidung des Users. Bei Fragen mit Antwort-Optionen oder an einer
  Freigabe-Stufe antwortet nur der User selbst.
- Karten-Knöpfe nennen, was sie meinen: Antworten den Versuch der Frage
  (`opt:<task>:<stufe>:<versuch>:<nr>`), „Nächste Stufe“ die erwartete Stufe
  (`next:<task>:<stufe>`). Passt das nicht mehr zum Stand, antwortet die API
  mit 409 und die Karte gilt als überholt.
  Sie deployen selbst: mit der lokalen `docker compose`-CLI aus dem
  Live-Ordner (Host-Pfad), auch über einen Docker-Proxy. Helfer-Container mit
  gemountetem `docker.sock` lehnt der Proxy ab, Skripte sollen sie nicht nutzen.
- Stufen auf Live-Repos (`live_repos`) laufen „hands-off“ bis zur
  Freigabe-Stufe: kein Commit, keine laufenden Dienste, kein Deploy.
  Ausnahmen stehen in `hands_off_allow`.
- Unbekannte Repos brauchen einen Klick.

## Reihenfolge am Ende, Schleifen, Deploy-Hinweise

- **Reihenfolge am Ende:** Hat der Task Dateien geändert, kommt der Prüfer vor
  den abschließenden Deploy, auch wenn der Plan es andersherum nennt. Folgt auf
  den letzten Prüfer noch eine Umsetzung, kommt davor ein weiterer dazu. Ein
  Deploy mitten im Plan (z. B. für einen Probebetrieb, danach weitere Stufen)
  bleibt, wo er steht. Reine Betriebs-Arbeit (keine Umsetzungs-Stufe gelaufen
  oder geplant, jede Deploy-Stufe braucht den Klick) behält „Deploy, dann
  Prüfer“: Vorher gäbe es nichts zu prüfen. Liegen im Arbeitsordner trotzdem
  Änderungen, lehnt der Worker das Übernehmen ab, bis ein Prüfer bestanden hat
  und danach keine andere Stufe mehr lief.
- **Schleifen:** Scheitert dieselbe Rolle erneut am selben offenen Befund, stoppt
  der Task: bei `high` nach zwei gescheiterten Läufen in Folge, bei `med` nach
  drei. `low` stoppt nie, und was ein bestandener Lauf durchgelassen hat, zählt
  nicht mit. `max_rounds` begrenzt weiterhin alles.
- **Deploy-Hinweise:** Eine Freigabe-Stufe bekommt die `next_hint`-Zeilen aller
  Stufen ab dem letzten bestandenen Lauf derselben Rolle. Sie sind Information,
  keine Erlaubnis.

## Infos sind keine Tasks

Scouts legen nur Tasks an, wenn etwas zu tun ist. Reine Infos gehen in den
Kanal. Umgesetzt ist das als Prompt-Regel und als Filter im Worker: Ein
Titel mit `[INFO]` geht nur in den Kanal.

## Isolation: Branch + Worktree pro Task

- **Start der ersten Stufe:** Der Worker legt einen Arbeitsordner pro Task
  an (`worker/workspace.py`).
  - Die Repos des Tasks (`task.repos`, ohne Angabe alle bzw. bei
    `isolate_repos` die des Projekts) sind `git worktree`s auf dem Branch
    `task/<id>` bzw. `<branch_prefix><id>`.
  - Der Rest sind Links auf den Live-Ordner, nur zum Lesen.
  - Ist die Projekt-Wurzel selbst ein Repo, wird sie mit ausgecheckt.
  - Ignorierte `.env`-Dateien werden hineinkopiert, damit Tests laufen.
- **Stufen** laufen dort. Env-Variablen, die auf den Live-Ordner zeigen,
  zeigen für sie auf den Arbeitsordner. Nach jeder Umsetzungs-Stufe
  committet der Worker auf den Task-Branch, ohne `.env`, Schlüssel und Links.
- **Review:** `GET /api/tasks/<id>/changes` liefert Stand und Diff des
  Branches.
- **Übernehmen** (nur per Klick aus der App):
  - `merge`: Rebase des Task-Branches auf den Live-Branch im Worktree, dann
    `merge --ff-only` im Live-Ordner. Einen Konflikt löst ein Agent im
    Task-Branch wie beim Abgleich unten, auch bei fertigen Tasks; danach
    laufen die Test-Suiten auf dem zusammengeführten Stand, und erst dann
    bewegt sich der Live-Ordner. Klappt das nicht oder gibt es lokale
    Änderungen an denselben Dateien, bleibt er unverändert. Das Übernehmen
    passiert auch automatisch vor einer Freigabe-Stufe, die aus dem
    Live-Ordner deployt.
  - `pr`: Branch pushen und einen Draft-PR pro Repo anlegen bzw.
    aktualisieren.
- **Abgleich mit dem Live-Branch** (`workspace.sync_live`): vor der
  Schluss-Stufe (`final`, z. B. reviewer) und vor einer Freigabe-Stufe holt
  der Worker den Live-Branch in den Task-Branch (Rebase, sonst Merge). So
  prüft der Reviewer, was übernommen würde. Bei echten Konflikten löst sie
  die zuletzt umsetzende Rolle in einer Sitzung im Arbeitsordner, beide
  Seiten bleiben erhalten. Das ist keine neue Stufe und zählt nicht gegen
  `max_stages`. Der Task-Chat bekommt Konflikt und Lösung als Meldung; die
  Test-Suiten laufen vor dem Übernehmen auf dem zusammengeführten Stand; der
  Reviewer erfährt, wenn das Testergebnis zu einem älteren Commit gehört. Klappt es
  nicht, scheitert die Freigabe-Stufe wie bisher mit der Dateiliste.
- **Test-Suiten** (`TEAMS.md`, Abschnitt „Test-Suiten“): Der Worker fährt die
  ganzen Suiten am Ende der letzten Umsetzungs-Stufe (vor Review und Release) und
  noch einmal beim Übernehmen. Tests, die mit demselben Fehler schon auf dem
  Live-Stand rot sind, halten einen Task nicht auf, werden aber genannt. Der
  Vergleichsordner bekommt die `.env`-Dateien, mit denen der Task angefangen hat
  (hat er eine selbst geändert, gilt dafür die aus dem Live-Ordner). Fehlt im
  Arbeitsordner eine, wird sie vor dem Testlauf ergänzt.
- **Scheitert „Übernehmen“**, kommt immer eine Meldung mit den Knöpfen „Erneut
  übernehmen“ und „Lead soll das klären“. Sie unterscheidet rote Tests, Tests
  ohne Ergebnis, einen Konflikt und einen Abbruch, nach dem der Stand des
  Live-Ordners unklar ist.
- **Stufen-Limit:** Stoppt ein Task, weil der neue Plan `max_stages`
  überschreiten würde, gibt es den Knopf „5 Stufen mehr erlauben & neu
  planen“ (`POST /plan` mit `more_stages`). Die Erhöhung gilt auch für den
  nächsten Plan.
- **Aufräumen** alle 10 Minuten:
  - erledigt und übernommen (bzw. alle PRs gemergt oder geschlossen):
    Worktree weg, Branch gelöscht
  - geschlossen oder gelöscht: Worktree und Branch weg
  - erledigt, aber nicht übernommen: bleibt, bis du übernimmst oder
    schließt
- Weil sich Tasks nicht in die Quere kommen, braucht es keine Sperre pro
  Repo. Es gilt nur die Obergrenze paralleler Stufen.

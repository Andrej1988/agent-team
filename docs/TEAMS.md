# Ein Team bauen — für jedes Thema

Ein **Team** gehört zu genau einem Projekt (einem Git-Repo oder einer Gruppe
von Repos). Es besteht aus Dateien, nicht aus Code:

```
teams/<projekt>/
  team.yaml            Repos, Rollen, Regeln, Gates, Scouts
  roles/<rolle>.md     ein Prompt pro Rolle (Front-Matter + Text)
  roles/common-prompt.md   Regeln und Ausgabeformat für jede Stufe
  scouts/<scout>.md    Auftrag eines Scouts
  scouts/_common.md    optional: Regeln für alle Scouts
  scouts/<datei>.sh    optional: Vorbereitungs-Skript (`prepare`)
```

Vorlagen:
- `templates/team-basic`: vier Rollen, für jedes Thema der Startpunkt
- `templates/team-webapp`: Software mit Build, Tests, Dependabot und Logs

## Vorgehen mit dem Nutzer (für Claude)

1. **Ziel klären:** Wofür ist das Repo da? Was ist ein guter Task: ein Text,
   eine Analyse, ein Fix, ein Datensatz, ein Kapitel? Woran erkennt man,
   dass er fertig und gut ist?
2. **Rollen ableiten:** Wer würde das in einem echten Team tun? Pro Rolle
   gilt: eine klare Verantwortung, `implement` (ändert Dateien) oder
   `advise` (liest und urteilt). Immer dabei sind `orchestrator`, `lead`
   und ein abschließender Prüfer (`reviewer` o. Ä.). Klein anfangen, meist
   reichen 2–4 Stufenrollen.
   Der abschließende Prüfer bekommt das stärkste Modell, nicht das billigste:
   Er muss den Diff ganz lesen und die Tests selbst ausführen, sonst winkt er
   durch. Für größere Umbauten lohnt ein `architect` (advise), der Zielbild und
   kleine Schritte entwirft, bevor jemand Code ändert.
3. **Gates festlegen:** Welche Prüfung darf nicht übersprungen werden?
   - `gate_roles` + `final`: Ein Prüfer muss am Ende bestehen.
   - `follow_up`: Nach Rolle X kommt immer Prüfer Y.
   - `metric_gates`: Zahlen müssen Schwellen erreichen.
   - `confirm_roles`: Diese Stufe startet nur nach Klick des Nutzers.
     Zwei solche Stufen laufen nur dann gleichzeitig, wenn beide Tasks ihre Repos
     nennen und keines teilen; sonst wartet die zweite, bis die erste fertig ist.
     Für alles, was nach außen wirkt: Deploy, Veröffentlichen, Versenden.
4. **Scouts festlegen:** Woher kommen Ideen? Den Lead-Lauf und den
   Wochenbericht gibt es immer. Dazu je nach Datenquelle eigene Scouts: das
   Repo selbst, Logs, Alerts oder eine API, die ein `prepare`-Skript abholt.
   Code-Projekte bekommen außerdem die wöchentlichen Scouts `refactor`
   (Struktur und Architektur) und `security` (Angriffsfläche, Rechte,
   Eingaben, Secrets) aus `templates/team-webapp`. Läuft etwas im Betrieb,
   gehört ein Scout für wiederkehrende Störungen dazu (Logs, Alerts, Backups).
5. **Prompts schreiben:** Pro Rolle das Vorgehen in wenigen Punkten, das
   Finding-Präfix (z. B. `EDT` für eine Lektorin) und was in die
   Zusammenfassung gehört. Deutsch oder Englisch, wie der Nutzer will.
6. **Sperren:** Was dürfen Agenten nie tun? Das gehört in
   `execute_conventions`, in `common-prompt.md` und, wo es technisch geht,
   in `deploy_guard` (`config/local.example.yaml`).

Beispiele für Rollen-Sets:

| Thema | Stufenrollen | Gate |
|---|---|---|
| Sachbuch / Doku | `author` (implement), `fact-checker` (advise), `editor` (advise, final) | Editor muss bestehen |
| Datenanalyse | `analyst` (implement), `methods-reviewer` (advise, final) | Zahlen per `metric_gates` |
| Website | `developer`, `content-writer` (implement), `reviewer` (final), `publisher` (`confirm_roles`) | Veröffentlichen nur per Klick |
| Trading-Strategien | `researcher`, `backtest-engineer`, `backtest-auditor` (`follow_up`, `metric_gates`, `metric_files`), `reviewer` | Kennzahlen aus Rohdaten berechnet |

## `team.yaml` — alle Schlüssel

```yaml
project: myproject              # = Projekt-ID in projects.yaml

worker:
  label: the my-repo repository (…)    # wie die Agenten das Projekt nennen
  execute_conventions: >-              # verbindliche Regeln für jede Stufe
    …

repos: [my-repo]                # Repo-Ordner unter dem Projekt-Root
repo_prefix: ""                 # Kurzform: "intraday" → "<prefix>intraday"
new_repo_pattern: '(?!)'        # Regex für Repos, die ein Task neu anlegen darf ('(?!)' = keine)
live_repos: []                  # Repos mit Live-Wirkung: Autopilot „full“ arbeitet dort nicht ohne Klick
isolate_repos: false            # true: Root ist ein gemeinsamer Ordner, Tasks sehen nur `repos`

roles:                          # Reihenfolge = Anzeige; jede Rolle braucht roles/<id>.md
  - id: worker
    description: Kurzbeschreibung für UI und Orchestrator
  - id: lead
    is_stage: false             # orchestrator und lead sind nie Stufen

gate_roles: [reviewer]          # deren Urteil gated, im UI nicht überspringbar
final:                          # jeder Plan endet mit dieser Rolle
  role: reviewer
  goal: >-
    …
  may_follow: [publisher]       # optional: diese Rollen dürfen nach dem Final kommen
                                # (Regeln zur Reihenfolge: TASKS-V2.md, „Reihenfolge am Ende“)
follow_up:                      # nach jeder Stufe von X kommt automatisch Y
  author:
    role: fact-checker
    goal: >-
      …
confirm_roles: [publisher]      # starten nie auf Autopilot, nur per Klick
wait_roles:                     # frühestens N Tage nach der vorigen Stufe
  paper-reviewer: {days: 14}
hands_off_allow:                # Ausnahmen von den Autopilot-Regeln (Freitext)
  - "the shared test DB may be reset"

metric_gates:                   # ein pass zählt nur, wenn die Zahlen passen
  methods-reviewer:
    sample_size: ">= 500"
    p_value: "<= 0.05"
metric_files: []                # Rollen, deren Zahlen zusätzlich aus Dateien berechnet werden
                                # (Backtest-Equity, optional Benchmark -> Alpha/Beta,
                                # worker/evidence.py); ohne metric_gates nur angezeigt
variant_penalty: {}             # Mehrfachtests: Schwellen steigen pro weiterer Variante

test_suites:                    # ganze Test-Suiten, die der Worker selbst ausführt
  backend:                      # Repo (Unterordner; "." = Root-Repo)
    run: >-                     # {repo} = Host-Pfad des Repos, {name} = Containername,
                                # {team} = Team-Ordner (z. B. für ein Hilfsskript)
      docker run --rm --name {name} --memory 4g -v {repo}:/app:ro -w /app
      backend:latest python -m pytest -q -p no:cacheprovider
    timeout_min: 20
    timeout_full_min: 90        # optional: der Befehl kennt einen Vollmodus (Nachtlauf, siehe unten)
    admit_min: 20               # optional: so lange darf der Lauf insgesamt auf Speicher warten
    selects_tests: true         # optional: der Befehl reicht $AT_PYTEST_ARGS an pytest weiter
    depends_on: [shared, "infra:lib"]   # optional: was die Suite außerhalb ihres Repos liest
                                # ("repo" oder "repo:ordner"). Ein grüner Lauf gilt beim
                                # Übernehmen nur weiter, solange auch das unverändert ist
    counts: false               # optional: kein pytest, nur der Exit-Code entscheidet (siehe unten)
test_suites_live:               # täglich auf dem Live-Stand
  hour: 3
  channel: myproject-tests      # rot -> Meldung hier (jeden Tag, bis es grün ist)
docker_gc:                      # Docker-Reste fertiger Tasks entfernen (Abschnitt unten)
  mode: on                      # on (Standard) | dry-run | off; auch env AT_DOCKER_GC
  images: dry-run               # alte Images: dry-run (Standard) | on | off; auch env AT_DOCKER_GC_IMAGES
  keep_days: 7                  # Images erst so lange nach der letzten Nutzung
  hour: 4                       # Tageslauf ab dieser Stunde
  disk_warn_pct: 80             # Warnung ab dieser Plattenbelegung
  channel: myproject-lead       # Plattenwarnung (Standard: test_suites_live- bzw. Lead-Kanal)

scouts:
  - id: ideas                   # Schlüssel; Auftrag in scouts/ideas.md
    role: worker                # roles/worker.md ist die Persona
    every_hours: 48
    model: sonnet
    max_proposals: 3
    channel: myproject          # Kanal, der die Zusammenfassung bekommt
    # optional:
    prepare: fetch.sh           # scouts/fetch.sh holt zuerst Daten (ohne LLM) und schreibt
                                # sie nach $SCOUT_OUT (Zeitfenster: $SCOUT_SINCE … $SCOUT_NOW;
                                # SINCE = Beginn des letzten erfolgreichen Laufs). Leere Datei =
                                # nichts Neues, kein Modell-Lauf. SCOUT_MANUAL=1: von Hand gestartet,
                                # SCOUT_READ_ONLY=1: der Scout hat keine Shell (tools / outside)
    tools: [Read, Grep, Glob]   # nur diese (oder weniger): keine Shell, kein Netz, kein Browser
    outside: true               # liest Texte von Fremden (Abschnitt „Rückmeldungen von Nutzern“)
    browser: true               # headless Chromium (nur im Docker-Betrieb); "shared" = der
                                # angemeldete Projekt-Browser (docs/BROWSER-TAKEOVER.md)
    ledger: true                # erledigte/blockierte Tasks im Prompt
    always: true                # läuft auch, wenn das Budget „warten“ sagt (nicht bei Pause)
  - id: lead                    # Lead-Lauf: empfiehlt, was als Nächstes startet
    role: lead
    lead: true
    every_hours: 24
    events: true                # Standard: dazwischen kleine Läufe, wenn ein Task fertig ist
                                # oder wartet (docs/TASKS-V2.md); false = nur im Takt
    channel: myproject-lead
  - id: weekly-report           # Wochenbericht im Lead-Kanal
    role: lead
    report: true
    every_hours: 168
    channel: myproject-lead
```

### Rückmeldungen von Nutzern (`outside: true`)

Für Texte, die Fremde schreiben (Feedback-Formular, öffentliche Bewertungen).
Darin kann eine Anweisung an den Agenten stehen. Der Scout liest sie deshalb
ohne Shell, und was daraus entsteht, startet nur der User:

- **Werkzeuge:** nur lesen (`tools`, ohne Angabe `Read, Grep, Glob`), nur im
  Projektordner und im Ordner seiner Eingabe. Gesperrt sind `.env*`, `*.env`
  und `/proc`; MCP-Server lädt er nicht. Die Claude-CLI braucht dafür
  `--restricted`; kennt sie das nicht, scheitert der Lauf. Mit `browser` oder
  anderen Werkzeugen startet er nicht.
- **Herkunft:** Der Worker (nicht das Modell) legt die Tasks mit
  `origin: outside` an. Folgen: `docs/TASKS-V2.md`, „Tasks aus Nutzer-Feedback“.
- **Spuren:** Zugangsdaten werden geschwärzt. Die Eingabedatei wird nach dem
  Lauf gelöscht, auch nach einem Fehler; Sitzung und voller Bericht werden
  nicht gespeichert. Was in Vorschlägen steht, bleibt in den Tasks: Das Skript
  soll nur liefern, was dort stehen darf (keine Namen, keine Konten).
- **Daten holen:** nur im `prepare`-Skript. Es schreibt allein nach
  `$SCOUT_OUT`; seine übrige Ausgabe steht bei einem Fehler im Log. Es soll
  ohne `SCOUT_READ_ONLY=1` abbrechen, bevor es etwas holt: Ein älterer Worker
  kennt `outside` nicht und gäbe den Text einem Agenten mit Shell.
- **Gemischte Stände:** Kennt die Web-App `origin` noch nicht, scheitert der
  Lauf; ein schon angelegter Task wird wieder geschlossen. Beim Zurückrollen auf
  einen Stand ohne `outside` zuerst den Scout aus `team.yaml` nehmen und seine
  offenen Tasks schließen: Der alte Stand beachtet ihre Herkunft nicht.
- **Ähnliches:** Ähnelt ein Vorschlag einem Task ohne diese Herkunft, bekommt er
  trotzdem einen eigenen („Ähnlich: #N“), damit sein Text nicht dort landet.

## Docker aufräumen (`docker_gc`)

Was eine Stufe in Docker anlegt, bekommt die Labels `at.project`, `at.task`
und `at.stage`: der Worker setzt `AT_DOCKER_LABELS`, der `docker`-Wrapper im
Worker-Image (`tools/docker-labels`) hängt sie an `run`, `create`, `build`,
`commit`, `volume create` und `network create`. Zugeordnet wird über Labels, nie allein
über Namen (Task-Nummern gibt es in jedem Projekt). `docker compose` bekommt
keine Labels.

Ein Image vererbt seine Labels an jeden Container, der aus ihm startet, egal wer
ihn startet. Deshalb steht auf einem Image unter eigenen Namen, wer es gebaut hat
(`at.image.task`, `at.image.stage`, `at.image.chat`; nur `at.project` bleibt), und
`at.task` auf einem Container heißt immer: von diesem Task gestartet. Bei
`docker commit` übernimmt das Image die Labels seines Containers; was für das
Image nicht gilt, setzt der Wrapper leer, und ein leeres Label zählt nicht. Ältere
Images und was auf ihnen aufbaut, tragen noch `at.task` selbst. Hat ein Container
dasselbe Label wie sein Image, zählt es deshalb nur, wenn auch der Name zum Task
passt (`task-<id>…`). Sonst bleibt er und wird, sobald er beendet ist, nur gemeldet.

**Wann:** wenn ein Task `done`/`closed` wird (beim Entfernen seines
Arbeitsordners) und einmal täglich für Verpasstes (`worker/docker_gc.py`).

**Entfernt wird nur:**
- beendete Container des Tasks (`docker rm -v`, mit ihren anonymen Volumes),
- vergessene Test-Datenbanken des Tasks, auch wenn sie noch laufen: Image
  `postgres`, `redis`, `valkey`, `mysql` oder `mariadb`, von einer Stufe ohne
  Freigabe-Rolle gestartet, nicht über Compose, älter als ein Tag. Andere
  laufende Container bleiben und werden gemeldet,
- Container von Scouts (Label `at.scout`, laufend oder beendet) nach einem Tag
  und ihre Netze (nur im Tageslauf),
- Netze des Tasks, die kein Container nutzt,
- Test-Images des Tasks: in einer Stufe gebaut (keine `confirm_roles`-Stufe),
  ungetaggt oder `task-…` benannt; andere Namen werden nur gemeldet,
- alte Images (`images`): ungetaggte des Projekts und Rollback-Stände, die
  seit `keep_days` kein Container benutzt hat. Rollback-Stand heißt: alle Tags
  beginnen mit `pre-`, `vor-`, `rollback-` oder `before-` (daneben ist
  `task-<id>` erlaubt) und der im Tag genannte Task ist fertig. Experimente
  mit anderem Namen bleiben.

„Zuletzt benutzt“ hält ein Sammler fest (alle 30 Minuten,
`<control>/docker-gc/usage.json`), nie das Bau-Datum. Hat er ein Image nie
gesehen, wartet die Löschung, bis er `keep_days` ohne Lücke gelaufen ist.
Rollback-Register: `<control>/docker-gc/rollback.jsonl`. Vor jeder
`confirm_roles`-Stufe trägt der Worker die Images der laufenden Container des
Projekts ein; eine Stufe kann selbst eintragen mit
`python -m agent_team.worker.docker_gc register --image <id> --service <dienst>`.
Image-IDs in `docs/tasks/*/deploy*.md` und `rollout*.md` eines Repos sind
ebenfalls geschützt, bis `keep_days` nach der letzten Änderung der Datei.

**Nie:** offene Tasks; Tasks, deren Worktree noch Commits hat, die nicht
übernommen sind, oder ungesicherte Änderungen (der Worktree eines erledigten
Tasks bleibt dann stehen); `:latest`; alles, was ein Container nutzt (auch ein
gestoppter); benannte Volumes und Objekte ohne Label (nur gemeldet).
Übrige Task-Ordner werden mit Größe gemeldet, nicht gelöscht. Ist der
Task-Status, das Register, das Nutzungsprotokoll oder der Docker-Bestand nicht
lesbar, wird nichts entfernt. Kein `prune`.

**Schalter:** `mode` gilt für alles, `images` zusätzlich für alte Images und
geht nie weiter als `mode`. `dry-run` löscht nichts und schreibt nur auf, was
entfernt würde. Alles steht in `<control>/docker-gc/gc.log`
(`ts | LEVEL | msg`; Probelauf-Zeilen mit `DRY`). In den Chat (`channel`) kommt
nur die Plattenwarnung: ab `disk_warn_pct` Belegung meldet der Tageslauf
`docker system df` und die größten Ordner.

### Chat-Container: Auslastung und Pause

Chat-Sitzungen setzen `AT_DOCKER_LABELS` ebenfalls (`worker/docker_gc.chat_label_env`):
ein Chat markiert seine Container mit `at.project` und `at.chat` (Kanal), der
Chat eines Tasks zusätzlich mit `at.task`; Stufen setzen wie oben
`at.project`, `at.task` und `at.stage`. Ob ein Container zu einem Chat oder
Task gehört, entscheidet `system/owned.py` über diese Labels. Dienste und was ein
Dienst selbst startet, gehören nie dazu: Sie tragen `com.docker.compose.oneoff`.
Projekt- und Dienstname von Compose sagen das nicht, denn sie stehen auch auf den
Images, die Compose gebaut hat.

- **Anzeige:** Chat-Kopf und Task-Seite zeigen eine Zeile mit CPU und RAM der
  eigenen Container (aus dem Stats-Speicher der Web-App, nur lesend; RAM
  ohne Seiten-Cache). Ohne eigene Container und ohne Pause fehlt die Zeile;
  ist die Docker-Anzeige nicht erreichbar, fehlen die Zahlen, eine gehaltene
  Pause zeigt aber weiter ihren Hinweis und „Fortsetzen“.
- **Pausieren/Fortsetzen:** der Knopf ruft `docker pause`/`unpause` über den
  Chat-Dienst. Pausiert werden nur Container, die per `inspect` zum Projekt
  und zum Chat oder Task gehören (der Task-Chat erfasst auch die Container
  der Stufen) und im Slice aus `AT_DOCKER_LIMITS.cgroup_parent` liegen;
  ein zwischenzeitlich beendeter Container wird übersprungen. Fortsetzen
  findet sie über die Labels, auch nach einem Neustart des Chat-Dienstes.
- **Speicher:** pausierte Container behalten ihren Arbeitsspeicher; die
  Pause gibt nur CPU frei und macht in der gemeinsamen Speicher-Schlange
  keinen Platz frei.
- **Solange pausiert:** der Autopilot des Chats wartet, bei einem Task starten
  keine neuen Stufen (`user_paused_at` in der Task-DB); Inbox, Task-Liste und
  Task-Chat zeigen „von dir pausiert“. Nach 2 Stunden Pause erscheint
  einmalig ein Hinweis im Chat; er kommt aus dem Chat-Dienst, ein Task, der
  nur über `user_paused_at` angehalten ist, bekommt keinen.
- **Nie betroffen:** Container mit dem Label `com.docker.compose.oneoff`
  (Compose-Dienste und was ein Dienst selbst startet) werden weder angezeigt
  noch pausiert.

## Test-Suiten (`test_suites`)

**Rote Tests:** Jede umsetzende Stufe muss zuerst die Ursache nennen (Code falsch,
Erwartung durch diesen Task überholt, Test wacklig) und darf keinen Test
abschwächen (`pipeline.RED_TEST_RULES`). Die Abschlussprüfung bekommt vom Worker
eine Liste der bestehenden Tests, die der Task gekürzt, gelöscht oder
übersprungen hat (`test_gate.changed_tests`, aus Git), und lässt keinen davon
ohne Begründung durch. Die Liste macht Code, das Urteil fällt der Agent.

**Vergessene Dateien:** Ebenso bekommt sie eine Liste der Ordner und Dateien, die
ein Task ganz oben in einem Repo neu anlegt (`test_gate.new_places`). Eine
Vergleichskopie oder Testausgabe dort heißt „nicht bestanden“; umsetzende Stufen
sollen solche Dateien nach `/tmp` legen (`pipeline.SCRATCH_RULE`).

Ob die Tests grün sind, entscheidet Code, nicht der Agent (`worker/suites.py`,
`worker/test_gate.py`). Immer die **ganze** Suite eines Repos — ein Test, der
nicht läuft, kann nicht rot werden.

1. **Start eines Tasks** (erste Umsetzungs-Stufe, nur die Repos, die der Task
   nennt): Was schon rot ist, erfährt der Agent als „nicht deine Aufgabe“ (außer
   der Task handelt davon), der Task läuft weiter. Kam die Suite zu keinem
   Ergebnis (Zeitlimit, Speicher), steht dort „nicht gemessen“. Nachgefragt wird
   nur, wenn das Ende alte und neue Fehler nicht trennen könnte: Import- oder
   Sammelfehler, eine Suite ohne `selects_tests`. Dann: mitreparieren (am Ende
   muss alles grün sein) oder anhalten.
2. **Ende der letzten Umsetzungs-Stufe** (Repos, die der Task geändert hat;
   Zwischenstufen dürfen rot sein). Freigabe-Rollen (`confirm_roles`) zählen
   nicht als Umsetzung: die Prüfung läuft vor dem Review, auch wenn danach noch
   ein Release kommt. Rot macht aus `pass` ein `fail` mit dem Befund
   `TESTS-<repo>`, der Task geht zur Reparatur zurück (die Reparatur-Stufe ist
   dann die neue letzte); dasselbe Repo zweimal hintereinander rot blockiert ihn.
3. **„Übernehmen“** (nach dem Rebase auf den Live-Branch, bevor der
   Live-Ordner sich bewegt): genau der Stand, der übernommen würde. Rot =
   nichts übernommen. War derselbe Inhalt (Commit oder Dateibaum) am selben Tag
   schon grün, läuft die Suite nicht noch einmal.
4. **Täglich auf dem Live-Stand** (`test_suites_live`, `worker/live_run.py`):
   fängt auch Commits außerhalb von Tasks. `<control>/suites/live.run` startet
   einen schnellen Lauf sofort; der Nachtlauf kommt trotzdem.

**Schon auf dem Live-Stand rot?** Ist ein Lauf bei 2 oder 3 rot, laufen genau
die Dateien mit roten Tests noch einmal auf dem aktuellen Live-Commit (eigener
Wegwerf-Worktree, `$AT_PYTEST_ARGS`). Ein Test gilt nur dann als alt, wenn er
dort mit derselben Fehlerzeile scheitert (Adressen, Temp-Pfade und Uhrzeiten
ausgenommen). Bleiben nur alte, geht es weiter: Befund `TESTS-BEKANNT-<repo>`
(medium) und eine Meldung im Chat nennen sie. Sonst wird abgelehnt, die neuen
stehen zuerst. Immer neu ist: ein Test in einer Datei, die der Task geändert hat,
ein Test, den der Task-Text nennt, eine andere oder fehlende Fehlerzeile. Gar
nicht verglichen wird ohne `selects_tests: true`, bei Import- und Sammelfehlern,
wenn die Liste der roten Tests unvollständig ist, oder wenn der Befehl einen
weiteren Grund für Rot nennt (eine Zeile mit „counts as red“ / „zählt als rot“).
Verglichen wird die eine Zeile, die pytest hinter die Test-Id schreibt: hat ein
`assert` einen eigenen Text, steht dort nur dieser, nicht die Werte. Ohne
Terminal schneidet pytest diese Zeile bei 80 Zeichen ab oder lässt sie weg, dann
gilt jeder rote Test als neu: der Befehl muss `COLUMNS=250` in den Container geben.

**Kein Ergebnis** (`timeout`, `admission`, `infra`) bei 2 oder 3: einmal wird
5 Minuten später von selbst neu gemessen (nicht, wenn ohnehin schon rote Tests
entscheiden). Danach:
- zweimal dasselbe Zeitlimit: zurück an den Agenten, Befund
  `TESTS-ZEITLIMIT-<repo>` mit dem zuletzt gelaufenen Test, falls die Ausgabe
  einen nennt; bei „Übernehmen“ an den Lead;
- alles andere: kein Testfehler, also auch kein Befund. Die Stufe wartet mit dem
  Knopf „Tests noch einmal messen“ (nur die Prüfung läuft, kein Agent) bzw.
  „Erneut übernehmen“. Nie gilt so ein Lauf als grün.

**Langsame Tests zum Thema** (`slow_on_change`): Tests, die der normale Lauf
auslässt, laufen bei 2 und 3 mit, wenn der Task ihren Gegenstand ändert:

```yaml
test_suites:
  backend:
    run: …
    slow_on_change:
      - paths: ["src/engine/**"]              # fnmatch, ** = beliebig tief
        tests: [tests/test_engine_slow.py]    # Pfade ab Repo-Wurzel
```

Passt eine geänderte Datei auf `paths` oder ist sie selbst eine der `tests`,
bekommt der Befehl `AT_SLOW_FILES="<datei> …"` und führt diese Dateien nach dem
normalen Lauf aus (`-m "slow or golden"`), innerhalb von `timeout_min`. Steht
danach keine zweite pytest-Schlusszeile in der Ausgabe, kennt der Befehl die
Variable nicht: die Prüfung sagt dann, dass die langsamen Tests NICHT liefen.

**Nachweis:** Zur letzten Umsetzungs-Stufe schickt der Worker immer, welche
Suiten liefen (`ran`) und warum andere nicht (`skipped: {repo: grund}`). Fehlt
das, zeigt die Stufe den Befund `TESTS-NACHWEIS` (medium). Beratende Stufen wie
der Reviewer bekommen Commit, Ergebnis und Abdeckung in den Prompt, mit Warnung,
wenn der geprüfte Commit nicht der gemessene ist. Umsetzungs- und Test-Stufen
sollen nur die betroffenen Testdateien fahren, der Reviewer nur gezielte.

**Wann ist ein Lauf grün?** Exit 0 *und* mindestens ein bestandener Test, über
alle pytest-Läufe des Befehls zusammen, und kein roter in deren Schlusszeilen
(eine Pipe ohne `pipefail` verschluckt den Exit-Code). Alles übersprungen oder gar keine
Testausgabe ist nicht grün. Der zweite Teil gilt für Ausgaben, die nach pytest
aussehen, und immer bei `selects_tests: true`. Andere Test-Programme: ohne
Schlüssel entscheidet der Exit-Code, sobald die Ausgabe nicht nach pytest
aussieht; `counts: false` schaltet das Zählen ganz ab, `counts: true` verlangt
immer ein „N passed“. Ein Lauf mit `$AT_PYTEST_ARGS`, der in einem Unterordner
nichts auszuführen hat, sagt das mit einer Zeile „keine ausgewählten Tests …“
(oder „no selected tests …“) und Exit 0; das ist in Ordnung.

**Art des Ergebnisses** (`kind`): `tests` (ein Urteil: grün, rote Tests, Code,
der sich nicht importieren lässt), `timeout`, `admission` (nie Speicher bekommen)
und `infra` (kein Urteil: Docker, Absturz, keine Ausgabe). Die letzten drei sind
nie grün, werden aber nicht als rote Tests gemeldet. Einmal wiederholt (mit dem
festen Speicherlimit) wird nur `infra`; stirbt ein pytest-xdist-Prozess auch im
zweiten Lauf, oder startet pytest wieder nicht (Fehler in `conftest.py` oder der
pytest-Konfiguration), gilt das als rot.

**Uhr und Speicherbudget:** `timeout_min` misst den Lauf, nicht das Warten. Kann
ein Container auf ein gemeinsames Speicherbudget warten müssen, gibt der Befehl
direkt vor seinem Start die Zeile `AT_WAITING` aus und der Container als Erstes
`AT_STARTED` (beliebig oft). Dazwischen steht die Uhr; alle Wartezeiten zusammen
dürfen `admit_min` dauern (Standard 20; im Vollmodus mindestens
`timeout_full_min`, dort begrenzt `AT_FULL_ADMIT_TIMEOUT` jeden Container). Ohne
diese Zeilen läuft die Uhr ab dem Start des Befehls.

**Warnungen:** Gibt der Befehl auf stdout eine Zeile `AT_WARN <text>` aus, ist das
ein Hinweis (z. B. übersprungene Tests, weil ein Dienst fehlt) und nie ein Urteil:
sie macht keine Suite rot und keine grün. Der Worker nimmt die Zeilen aus dem
Bericht heraus (höchstens 50 je Lauf, je 300 Zeichen) und legt sie in `live.json`
unter `repos.<repo>.warnings` ab. In der Meldung des täglichen Laufs stehen sie in
einem eigenen Abschnitt. Sind alle Suiten grün, kommt nur dann eine Meldung (Stufe
`info`), wenn eine Warnung neu oder erledigt ist, nicht jede Nacht für denselben
Text. Zahlen, die sich ständig ändern, gehören deshalb nicht hinein. „Erledigt“
gilt eine Warnung erst nach einem vollständigen grünen Lauf. In Task-Meldungen
erscheinen Warnungen nicht.

**Schlange:** Es läuft immer nur eine Suite. Tasks kommen vor dem täglichen Lauf,
sonst gilt die Reihenfolge; wer 45 min gewartet hat, ist als Nächster dran. Der
Task-Chat zeigt, worauf ein Lauf wartet. Ein Ausgangsstand, der schon bekannt ist
(Nachtlauf oder ein anderer Task, gleicher Commit), wartet nicht; messen zwei Tasks
denselben Commit, läuft die Suite einmal und der zweite übernimmt das Ergebnis.

**Nachtlauf in zwei Phasen:** Zuerst laufen die normalen Suiten aller Repos durch
die Schlange, danach die langsamen Tests der Suiten mit `timeout_full_min`, eine
nach der anderen, aber **neben** der Schlange: Tasks testen währenddessen weiter,
der Speicher wird je Container über das gemeinsame Budget zugeteilt. Phase 2
beginnt höchstens 3 Stunden nach `hour` (sonst entfällt sie, mit Meldung), darf
aber länger dauern. Der Befehl bekommt dafür `AT_FULL=1 AT_FULL_ONLY=1`, das
Zeitlimit `timeout_full_min` und `AT_FULL_ADMIT_TIMEOUT=900` (Sekunden, die ein
Container auf Speicher warten darf). Er gibt
`… default run rc=0 (skipped, AT_FULL_ONLY) …` aus und danach je Datei eine Zeile
`AT_FULL_RESULT <schlüssel> <datei> <marker> rc=<n> dur=<s> … [error=<grund>]`.
Kennt er `AT_FULL_ONLY` nicht, läuft die normale Suite davor noch einmal
(`… default run rc=<n> …`); das kostet nur Zeit. Eine rote Datei oder gar keine
Zeile macht die Suite rot. Beim Zeitlimit bekommt der Befehl TERM und 30 s zum
Aufräumen seiner Container, dann KILL. Tasks, „Übernehmen“, der Knopf „Tests
jetzt“ und ein tagsüber nachgeholter Lauf bleiben schnell.

**Zustand des täglichen Laufs** (`<control>/suites/live.json`): nach jedem Repo
gespeichert. Nach einem Neustart geht es mit den übrigen Repos weiter (gleicher
Commit = Ergebnis bleibt), höchstens zwei Anläufe pro Nacht, dann eine Meldung.
Je Repo stehen dort `ok`, `default_ok` (nur Phase 1), `kind`, alle roten Tests,
`full`, `warnings` und `at`. Hatte der Live-Ordner uncommittete Änderungen (`dirty`) oder
wechselte sein Commit während des Laufs (`moved`), steht das in der Meldung und
kein Task übernimmt das Ergebnis als Ausgangsstand. Ein fehlender Ordner ist rot.
Kommt die Meldung nicht an, wird sie später noch einmal geschickt.

**Welcher Lauf war das?** Jede Meldung über einen Testlauf beginnt damit:
„🌙 Nachtlauf“, „🌙 Nachtlauf (tagsüber nachgeholt)“, „🧪 Testlauf von Hand“
(Knopf „Tests jetzt“) oder „🧪 Normaler Testlauf“ (Tasks und „Übernehmen“).

**Neustart während eines Laufs:** Beim Start entfernt der Worker Container
eigener Suite-Läufe, die ein Neustart abgeschnitten hat (`task-…-suite-…` mit
dem `at.project` des Projekts und `at.suite`, das nur der Worker setzt). Beim
Beenden beginnt kein wartender Lauf mehr. Solange `<control>/drain` liegt,
schreibt der Worker `<control>/in-flight.json` (`at`, `work` = Stufen, Pläne und
„Übernehmen“, `suites` = laufende und wartende Läufe, `careful` = davon
Freigabe-Stufen und „Übernehmen“, `tasks` = Paare aus Task und Rolle für die
Anzeige); ein Deployer wartet, bis `work` und `suites` 0 sind, und bricht nie
von selbst ab, was in `careful` steht. Ein trotzdem abgebrochenes „Übernehmen“
wird im Task-Chat gemeldet und nie von selbst wiederholt.

**Unterbrochene Stufen:** Wird der Lauf einer Stufe abgeschnitten, macht sie
nach dem Neustart in derselben Claude-Sitzung weiter (`session_attempt` =
`attempt`), höchstens zweimal je Versuch, danach mit einem neuen Agenten. Beide
bekommen gesagt, dass sie erst nach laufenden Containern und schon wirksamen
Befehlen sehen sollen. Die Endprüfung und Codex beginnen immer neu.

**Verlauf:** `<control>/suites/history.jsonl` bekommt je Suite-Lauf eine Zeile
(Anlass, Task, Repo, Commit, Art, Dauer, Wartezeiten, Zahlen, rote Tests; keine
Ausgaben), höchstens etwa 2 MB.

**Änderungen an `test_suites`** gelten ohne Neustart des Workers, wenn die Datei
lesbar ist und noch alle bisherigen Suiten enthält (sonst bleibt der alte Stand,
mit Hinweis im Log). Eine Suite entfernen oder `test_suites_live` ändern:
Worker neu starten.

Befehle laufen im Worker mit `bash -c`; über den Docker-Proxy brauchen
Container ein `--memory`, Namen mit `{name}` (beginnt mit `task-`). Repo nur
lesend einhängen (`:ro`) und Caches abschalten (`-p no:cacheprovider`,
`PYTHONDONTWRITEBYTECODE=1`), damit der Lauf nichts im Repo hinterlässt. Mit
`-e COLUMNS=250` schreibt pytest den Fehlertext vollständig hinter jede rote
Test-Id (sonst kürzt es auf 80 Zeichen); der Worker übernimmt ihn in den Bericht.

**Neuer Code braucht Tests** (Ende der letzten Umsetzungs-Stufe, je geändertem
Repo mit Suite): Code geändert, aber keine Testdatei → `fail` mit
`TESTS-FEHLEN-<repo>`. Mit `selects_tests: true` (der Befehl reicht
`$AT_PYTEST_ARGS` an pytest weiter) laufen die neuen Testdateien zusätzlich
gegen den Stand vor dem Task; sind sie dort grün, gibt es den Befund
`TESTS-LEER-<repo>` für den Reviewer (bei reinem Refactor richtig). Eine
Folgeregel `follow_up: {implementation-engineer: {role: test-engineer}}`
sorgt dafür, dass nach jeder Umsetzung eine Test-Stufe kommt (vor dem Review).

**Abdeckung messen:** Der Worker setzt bei der Abschluss-Prüfung und beim
täglichen Live-Lauf `AT_COVERAGE=1`. Ein Befehl, der das unterstützt, misst die
Zeilenabdeckung (z. B. pytest-cov) und gibt eine Zeile
`AT_COVERAGE <schlüssel> <unterordner> <json>` aus, json =
`{datei: [ausgeführte Zeilen, fehlende Zeilen]}` als Bereiche (`[1, [3, 7]]`).
Bei der Abschluss-Prüfung zählt der Worker, wie viele *geänderte* Codezeilen die
Suite ausführt; unter `test_coverage: {diff_min: 80}` (Prozent, 0 = nur messen)
bekommt der Reviewer den Befund `TESTS-ABDECKUNG-<repo>` mit den nicht
ausgeführten Zeilen (Urteil bleibt). Der Live-Lauf legt je Repo Gesamtwert,
Verlauf und die Dateien mit dem meisten ungetesteten Code in
`<control>/suites/coverage.json` ab; ein Scout mit `coverage: true` bekommt das
in den Prompt und entscheidet danach, wo Tests fehlen.

**Unnötige Läufe fallen weg:**
- Ausgangsstand: Steht ein Repo noch auf dem Commit, den der tägliche Live-Lauf
  (höchstens 30 h alt) grün getestet hat, und hat der Task dort noch nichts
  geändert, gilt dieses Ergebnis — die Suite läuft nicht noch einmal.
- Abschluss und „Übernehmen": Hat der Task in einem Repo nur Doku geändert
  (`.md`, `.txt`, `.rst`) und liest kein Test eine dieser Dateien, wird dessen
  Suite übersprungen („nur Doku geändert").
- `code_only_roles: [test-engineer]`: Hat der Task bis zu dieser Stufe weder Code
  noch Tests geändert, besteht der Worker sie selbst, ohne Agent. Das gilt nur
  nach einer fertigen Umsetzungs-Stufe: Beginnt der Task mit der Test-Stufe, sind
  die Tests selbst die Aufgabe, und der Agent läuft. Ist sie die
  letzte Umsetzungs-Stufe, läuft die Abschluss-Prüfung trotzdem (eine
  Konfigurationsänderung kann eine Suite rot machen).

**Speicher passt sich an:** Gibt der Container am Ende seinen Höchstverbrauch
aus (`echo "AT_MEMORY_PEAK $AT_KEY $(cat /sys/fs/cgroup/memory.peak)"`, Schlüssel
= Containername ohne `task-<scope>-suite-`), merkt sich der Worker die letzten
Werte (`<control>/suites/memory.json`) und gibt dem nächsten Lauf
`AT_SUITE_MEMORY="<schlüssel>=<größe> …"` mit: das 1,5-Fache des höchsten
jüngsten Werts, mindestens 1 GiB. Der Befehl nimmt diesen Wert statt seines
festen `--memory` (der feste bleibt die Rückfallgrenze). Endet ein Lauf ohne
Testergebnis, wiederholt der Worker ihn einmal mit dem festen Wert.

## Rollen-Datei `roles/<id>.md`

```markdown
---
id: author
label: Autorin
kind: implement            # implement = darf Dateien ändern, advise = nur lesen
default_model:             # leer = Standard; sonst opus / sonnet / haiku
tier: normal               # Gewichtsklasse für die Task-Komplexität: heavy / normal / light
---
## Role — Author (implement)

Was die Rolle tut, in wenigen Punkten. Finding-id prefix: `AUT`.
Was in die Zusammenfassung gehört.
```

**Komplexität und Modell:** Hat ein Task eine Komplexität (niedrig / mittel /
hoch), bestimmt sie zusammen mit `tier` das Modell der Stufe statt
`default_model`:

| Komplexität | heavy (schwer) | normal | light (leicht) |
|---|---|---|---|
| hoch    | Opus   | Opus   | Sonnet |
| mittel  | Opus   | Sonnet | Sonnet |
| niedrig | Sonnet | Sonnet | Haiku  |

`heavy` für Rollen, deren Fehler teuer oder schwer zu sehen sind (Architektur,
Daten, Modelle, Audits, Sicherheit), `light` für Routine (Tests ausführen,
Release, Betrieb). Fehlt `tier`, folgt es aus `default_model` (opus → heavy,
haiku → light, sonst normal). Ein Modell, das der Orchestrator für eine Stufe
festlegt, geht vor. Ohne Komplexität gilt weiter `default_model`.

`roles/common-prompt.md` wird jeder Stufe vorangestellt. Es enthält die
harten Regeln und das Ausgabeformat `# Stage result`. Den JSON-Block nicht
umbauen, das Backend parst ihn. Der Orchestrator braucht in
`roles/orchestrator.md` die Tabelle der planbaren Rollen und das Format
`# Plan`. Beides aus einer Vorlage übernehmen und nur die Rollen anpassen.

## Prüfen

```bash
PYTHONPATH=src .venv/bin/python -c \
  "from pathlib import Path; from agent_team.tasks import agent_roles as a; \
   c=a.load_catalog(Path('~/.agent-team/teams/<id>').expanduser()); print([r.id for r in c.ROLES])"
tools/run-local.sh --check
```

Danach einen kleinen echten Task durchlaufen lassen und den Prompt nach dem
ersten Ergebnis schärfen. Gute Teams entstehen durch zwei, drei solche
Runden, nicht beim ersten Entwurf.

# Betrieb mit Docker (Server)

Für den Einstieg ist der lokale Start einfacher ([SETUP.md](SETUP.md)).
Docker lohnt sich, wenn agent-team dauerhaft auf einem Server läuft und du
es von unterwegs als PWA mit Push nutzen willst. Die Images bauen aus diesem
Repo:

```bash
docker build -t agent-team-web:latest .                         # Web-API + App
docker build -f Dockerfile.chat -t agent-team-chat:latest .     # Chat-Dienst und Worker
```

Deine Compose-Datei, `projects.yaml` und die Daten gehören in ein eigenes
(privates) Repo bzw. einen eigenen Ordner, nicht hierher.

## Dienste

| Dienst | Image | Aufgabe |
|---|---|---|
| web | `agent-team-web` | API, App, Tasks-DB, Inbox, Alarme |
| chat | `agent-team-chat` | Chat-Sitzungen (Claude Agent SDK) |
| worker-<projekt> | `agent-team-chat`, `command: /opt/agent-team/worker-entrypoint.sh` | Stufen, Scouts, Lead eines Projekts |
| Tunnel (optional) | z. B. `cloudflare/cloudflared` | Zugang von außen |

## Zugriff und Rechte

Im Docker-Betrieb prüft die Web-App:
- **Browser:** Er muss ein gültiges **Cloudflare-Access-JWT** mitbringen
  (`AT_ACCESS_TEAM`, `AT_ACCESS_AUD`). Ohne Access gibt es keinen Zugang über
  den Browser. Starten und Übernehmen gehen nur so.
- **Worker und Chat:** Sie kommen über ein internes Docker-Netz
  (`AT_INTERNAL_NET`, CIDR) ohne JWT. Starten und Übernehmen können sie
  nicht.
- **Alarm-Absender:** Programme aus `AT_NOTIFY_NET` dürfen nur
  `POST /p/<projekt>/api/notify/<kanal>`.
- **Fremde Webseiten:** Schreibende Anfragen und WebSockets aus einem Browser
  müssen von der App selbst kommen (`Sec-Fetch-Site`, sonst `Origin` = eigener
  Host), sonst 403. Der Tunnel muss den `Host`-Header deshalb unverändert
  durchreichen (bei cloudflared kein `httpHostHeader` setzen).
- **Chat-Dienst:** Wer Port 8001 erreicht, kann Agenten beauftragen. Darum
  verlangt er außer bei `GET /healthz` ein gemeinsames Geheimnis,
  `AT_CHAT_TOKEN`: derselbe Wert bei **web** und **chat**, sonst nirgends. Die
  Worker brauchen es nicht. Erzeugen: `openssl rand -hex 32`. Fehlt es
  beim Chat-Dienst, antwortet er auf alles andere mit 503 (Logzeile
  `AT_CHAT_TOKEN is not set`); fehlt oder unterscheidet es sich nur bei web,
  mit 403. Agenten erben es nicht. Sie laufen im Chat-Container aber unter
  demselben Benutzer und könnten es dort aus `/proc` lesen: Es schützt vor
  Nachbar-Containern im selben Netz, nicht vor den Chat-Agenten selbst.

Den web-Container nicht direkt ins Internet stellen, nur hinter dem
Tunnel bzw. Access.

## Gerüst

Vorlage zum Anpassen, nicht 1:1 lauffähig: Pfade, Netze und Access-Werte
sind deine.

```yaml
name: agent-team
services:
  web:
    image: agent-team-web:latest
    user: "1000:1000"
    environment:
      AT_ACCESS_TEAM: <team>.cloudflareaccess.com
      AT_ACCESS_AUD: <application audience tag>
      AT_INTERNAL_NET: 172.30.0.0/24          # Subnetz von "internal"
      AT_CHAT_URL: http://chat:8001
      AT_CHAT_TOKEN: ${AT_CHAT_TOKEN:?fehlt}  # aus .env, gleicher Wert wie bei chat
      AT_TRIGGER_DIR: /data/triggers          # Aufträge, die nur dein Klick setzt (siehe unten)
      AT_BUDGET_CONFIG_DIR: /data/budget-config   # Budget-Einstellungen, nur web schreibt
    volumes:
      - ./config:/app/config:ro               # projects.yaml
      - ./data:/data
      - /srv/git/myproject/.agents/team:/teams/myproject:ro
    networks: [internal, public]
    read_only: true
    tmpfs: [/tmp]

  chat:
    image: agent-team-chat:latest
    environment:
      AT_DATA_DIR: /data
      AT_CHAT_TOKEN: ${AT_CHAT_TOKEN:?fehlt}  # nur web und chat, nicht die Worker
      AT_HOST_GIT: /srv/git                   # Host-Pfad der Repos (für die Scope-Prüfung)
      AT_BUDGET_CONFIG_DIR: /data/budget-config   # wie bei web; hier nur lesbar
    volumes:
      - ./config:/opt/agent-team/config:ro
      - ./data:/data:ro                       # lesen ja, schreiben nur das Folgende
      - ./data/chat:/data/chat
      - ./data/budget:/data/budget
      - /srv/git/myproject:/workspaces/myproject
      - claude-config:/home/devuser/.claude   # Claude-Login, mit den Workern geteilt
    networks: [internal]

  worker-myproject:
    image: agent-team-chat:latest
    command: ["/opt/agent-team/worker-entrypoint.sh"]
    environment:
      TASKS_API_URL: http://web:8000/p/myproject
      TASKS_CONTROL_DIR: /control
      TASKS_TRIGGER_DIR: /triggers
      WORKER_CWD: /workspaces/myproject
      WORKER_TEAM_DIR: /teams/myproject
      WORKER_HOST_ROOT: /srv/git/myproject             # gleiche Pfade innen wie außen,
      WORKER_WORKTREE_ROOT: /srv/git/.task-worktrees/myproject   # damit Worktrees stimmen
    volumes:
      - /srv/git/myproject:/workspaces/myproject
      - /srv/git/myproject:/srv/git/myproject
      - /srv/git/.task-worktrees/myproject:/srv/git/.task-worktrees/myproject
      - ./data/projects/myproject/control:/control
      - ./data/triggers/myproject:/triggers:ro
      - ./data/projects/myproject/control/decisions.jsonl:/control/decisions.jsonl:ro
      - /srv/git/myproject/.agents/team:/teams/myproject:ro
      - claude-config:/home/devuser/.claude
    networks: [internal]

networks:
  internal: {ipam: {config: [{subnet: 172.30.0.0/24}]}}
  public: {}
volumes:
  claude-config: {}
```

### Aufträge, die nur dein Klick setzt

„Übernehmen“ und „Jetzt laufen lassen“ erreichen den Worker als Datei. Im
Control-Ordner könnte sie jeder Stufen-Agent selbst anlegen, denn der
Worker-Container hat ihn beschreibbar. Mit `AT_TRIGGER_DIR` (web) und
`TASKS_TRIGGER_DIR` (Worker) liegen sie in einem eigenen Ordner, den nur
die Web-App beschreibt: `<AT_TRIGGER_DIR>/<projekt>/…`, beim Worker `:ro`
eingebunden. Der Worker meldet einen Auftrag über die API als übernommen,
die Web-App löscht die Datei; vorher startet nichts. Dateien am alten Ort
lösen dann nichts mehr aus. Beide Variablen gehören zusammen: nur eine
gesetzt heißt, dass die Web-App an einen Ort schreibt, an dem der Worker
nicht liest. Ohne beide bleibt alles im Control-Ordner (lokaler Modus).

Die Ordner vor dem ersten Start selbst anlegen, sonst legt Docker sie als
root an und die Web-App kann nicht hineinschreiben (aus der Datei
`decisions.jsonl` würde sogar ein Verzeichnis):

    mkdir -p data/triggers/myproject data/chat data/budget data/projects/myproject/control
    touch data/projects/myproject/control/decisions.jsonl

Der Worker meldet beim Start im Log, woher er Aufträge nimmt. Findet er
später eine Auftragsdatei am alten Ort, verwirft er sie und schreibt das in
den Task-Chat bzw. den Kanal des Laufs. Kommt diese Meldung nach jedem
Klick, fehlt der Web-App `AT_TRIGGER_DIR`.

### Was Agenten in `data/` nicht ändern können

Der Chat-Container bekommt `data/` nur lesend. Schreiben muss der
Chat-Dienst nur in `data/chat` (Verläufe, Zustand, Uploads) und
`data/budget` (Verbrauchsmessungen).

- **Deine Entscheidungen** (`decisions.jsonl`, daraus lernen Lead und
  Scouts): schreibt nur die Web-App, auch deine Klicks auf Karten im
  Lead-Kanal. Der Chat liest sie über `data/`, der Worker über die Zeile
  oben (`:ro`, als einzelne Datei über dem beschreibbaren Control-Ordner).
  Die Datei wird nur fortgeschrieben; ersetze sie nie per Umbenennen
  (`sed -i`, Editor), sonst sieht der Worker bis zum Neuerstellen die alte.
- **Budget-Einstellungen** (Reserve, manuelle Pause): mit
  `AT_BUDGET_CONFIG_DIR` bei web und chat liegen sie in einem Ordner, den
  nur die Web-App beschreibt. Beim ersten Start übernimmt die Web-App die
  bisherige `data/budget/config.json` dorthin; danach zählt die alte Datei
  nicht mehr.

Offen bleibt: Die Messwerte in `data/budget` kann ein Chat-Agent fälschen
(der Pacer rechnet damit; die manuelle Pause betrifft das nicht). Alle
Chat-Verläufe liegen gemeinsam in `data/chat`. Stand und Diff eines
Task-Branches (`control/worktrees/<id>.json`, `.diff`), die die App vor
„Übernehmen“ zeigt, schreibt der Worker in den Control-Ordner, den auch
Stufen-Agenten beschreiben: Was übernommen wird, ist der Branch, nicht
dieser Diff. Prüfe vor dem Übernehmen im Zweifel den Branch selbst.

Weitere Env-Variablen (Auswahl):
- `AT_BUDGET_MODE` (`subscription` | `usd`), `AT_BUDGET_USD_DAY` /
  `AT_BUDGET_USD_WEEK`, `AT_BUDGET_CONFIG_DIR` (siehe oben)
- `WORKER_APPLY_MODE` (`merge` | `pr`), `AT_TASK_BRANCH_PREFIX`
- `AT_GIT_IDENTITY` (`agents` | `user`), `AT_GIT_DOMAIN`
- `AT_DEPLOY_GUARD` (JSON, siehe `src/agent_team/guard.py`)
- `TASKS_AGENT_BACKEND`, `WORKER_REFINE_MODEL`, `WORKER_EXECUTE_MODEL`
- `AT_VAPID_SUB` (Kontakt für Web-Push)

Docker-Socket für Worker und Chat nur einbinden, wenn Stufen selbst
Container starten sollen, z. B. für Tests mit den Abhängigkeiten des
Projekts. Wer den Socket hat, hat Root auf dem Host.

### Konnektoren und MCP-Werkzeuge

Eine Sitzung, die mit deinem Konto angemeldet ist, bekommt die Konnektoren
des Kontos (Mail, Dateien, Broker …) und die MCP-Server installierter Plugins
als Werkzeuge. Chats laufen ohne Rückfragen, darum sind alle MCP-Werkzeuge
(`mcp__*`) gesperrt (`mcp_guard.py`). Ausgenommen sind nur Server, die du
selbst benennst:

- der Browser eines Kanals mit `browser_mcp` (eigene Prüfung,
  `docs/BROWSER-TAKEOVER.md`),
- die eigenen Server eines Projekts, in `projects.yaml` beim Projekt:
  `mcp_servers: [playwright]` (Namen wie in dessen `.mcp.json`). Für Stufen
  und Scouts dasselbe beim Worker: `AT_MCP_SERVERS: playwright`.

Konnektoren und Plugin-Server gelten nie als eigene Server.

Pro Kanal (oder für alle Kanäle eines Projekts unter `defaults`) stellst du
ein, was der Chat mit den übrigen MCP-Werkzeugen darf:

```yaml
chat:
  defaults: {connectors: "off"}
  channels:
    - {id: demo, cwd: /workspaces/demo}                       # gesperrt
    - {id: demo-post, cwd: /workspaces/demo, connectors: read}
    - {id: demo-streng, cwd: /workspaces/demo, connectors: ask}
```

| Wert | Wirkung |
|---|---|
| `off` (Standard) | Jeder Aufruf wird abgelehnt; die Konnektoren werden gar nicht geladen (`ENABLE_CLAUDEAI_MCP_SERVERS=false` für die Sitzung). |
| `read` | Lesende Aufrufe gehen durch, alles andere zeigt eine Freigabe-Karte. |
| `ask` | Jeder Aufruf zeigt eine Freigabe-Karte. |

Was „lesend“ ist, entscheidet der Werkzeugname (`get_…`, `list_…`,
`search_…`, `read_…`, `fetch_…` …). Ein unbekannter Name gilt als schreibend.
Die Karte zeigt Werkzeug, Empfänger und den ganzen Inhalt; eine Freigabe gilt
für genau einen Aufruf. Zugangsdaten im Inhalt sind auf der Karte geschwärzt
(mit Hinweis), Empfänger nie. Verweist ein Aufruf auf vorhandene Daten (einen
Entwurf, eine Mail, eine Datei per ID), steht das als Warnung auf der Karte:
deren Inhalt und Empfänger sind im Aufruf nicht enthalten und deshalb nicht
sichtbar. Ohne Antwort oder bei einem Fehler der Prüfung wird abgelehnt. Task-Chats, Prüf-Chats und eigene Chats („Neuer Chat“) bleiben
immer gesperrt. Nach einer Änderung den Chat-Dienst neu starten.

Unbeaufsichtigte Läufe (Stufen, Scouts) bekommen nie Konnektoren. Ein
`claude`, das ein Agent per Bash startet, wird abgelehnt, wenn
`--strict-mcp-config` fehlt (damit lädt es nur Server aus `--mcp-config`).
Ebenso abgelehnt wird ein Befehl, der `ENABLE_CLAUDEAI_MCP_SERVERS` setzt
(außer auf `false`) oder löscht. Der Befehl wird dafür wie von der Shell
gelesen: Text in Anführungszeichen (Suchmuster, Commit-Nachrichten) zählt
nicht, `$(…)`, `bash -c` und Here-Dokumente an eine Shell zählen.

Grenzen: Das sind Hooks, also ein Stolperdraht. Bei `read` landet fremder
Text (Mails, Dokumente) in einer Sitzung, die ohne Rückfragen arbeitet. Und
solange im Claude-Profil der Agenten eine volle Anmeldung liegt
(`claude auth login`), kann ein Agent mit Shell die Anmeldedatei lesen und
die Konnektoren am Hook vorbei ansprechen. Hart getrennt ist es erst mit
einer Anmeldung, die keine Konnektoren kann: ein Token aus
`claude setup-token` als `CLAUDE_CODE_OAUTH_TOKEN` (laut Claude-Code-Doku
lädt es keine Konnektoren) und keine Anmeldedatei im Profil. Dann wirken
`read` und `ask` nicht mehr, weil es keine Konnektoren gibt.

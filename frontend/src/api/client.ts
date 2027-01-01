// API client for agent-team.
//
// The tasks API is per project: /p/<project>/api/tasks/... (same paths below
// the prefix as the original /api/tasks, which this was ported
// from). The current project is module state, set by the app shell before a
// project page renders (setProject).

import { deploying, RESTARTING } from '../deployState'

let project = ''

export function setProject(id: string) {
  project = id
}

export function currentProject(): string {
  return project
}

const P = () => {
  if (!project) throw new Error('no project selected')
  return `/p/${project}`
}

// The usage probe (a paid haiku call) only runs while the user is looking at
// the app — background polling of a hidden tab does not count.
const seen = (): Record<string, string> =>
  typeof document !== 'undefined' && document.visibilityState === 'visible' ? { 'X-AT-Visible': '1' } : {}

/** An expired login answers with a redirect to another origin, which fetch
 *  only reports as a network error. Reload so the login page can show (at most
 *  once a minute, never over a half-typed text). */
async function reloadIfLoggedOut(): Promise<void> {
  const r = await fetch('/api/version', { redirect: 'manual', cache: 'no-store' }).catch(() => null)
  if (r?.type !== 'opaqueredirect') return
  const el = document.activeElement as HTMLInputElement | null
  if (el && (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') && el.value) return
  const last = Number(sessionStorage.getItem('at.login.reload') || 0)
  if (Date.now() - last < 60_000) return
  sessionStorage.setItem('at.login.reload', String(Date.now()))
  location.reload()
}

/** Reads are retried: when the app wakes up, the network often is not there
 *  yet and the first requests fail. */
async function fetchRead(path: string): Promise<Response> {
  const pause = (ms: number) => new Promise((done) => setTimeout(done, ms))
  for (const wait of [700, 2000, 4000, 0]) {
    try {
      return await fetch(path, { credentials: 'same-origin', headers: seen() })
    } catch {
      if (wait) await pause(wait)
    }
  }
  // Deploy restart: keep waiting (up to ~2 min) instead of an error.
  for (const wait of [5000, 10000, 15000, 30000, 60000]) {
    if (!deploying()) break
    await pause(wait)
    try { return await fetch(path, { credentials: 'same-origin', headers: seen() }) } catch { /* still down */ }
  }
  await reloadIfLoggedOut()
  throw new Error(deploying() ? RESTART_MSG : 'Keine Verbindung zum Server')
}

const RESTART_MSG = 'Dienste starten nach dem Deploy neu — gleich nochmal versuchen'

/** A read during a deploy restart answers 502/503/504: wait and retry. */
async function fetchReadSettled(path: string): Promise<Response> {
  let res = await fetchRead(path)
  for (const wait of [3000, 5000, 10000, 15000, 30000, 60000]) {
    if (!RESTARTING.has(res.status) || !deploying()) break
    await new Promise((done) => setTimeout(done, wait))
    res = await fetchRead(path)
  }
  return res
}

async function get<T>(path: string): Promise<T> {
  const res = await fetchReadSettled(path)
  if (!res.ok) throw new Error(RESTARTING.has(res.status) && deploying() ? RESTART_MSG : `${res.status} ${res.statusText}`)
  return res.json()
}

/** Fired after every change sent to the server, so the header counters reload
 *  at once instead of at their next poll. */
export const CHANGED_EVENT = 'at:changed'

async function send<T>(path: string, method: 'POST' | 'PUT' | 'PATCH' | 'DELETE', body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method,
    credentials: 'same-origin',
    headers: body !== undefined ? { 'Content-Type': 'application/json', ...seen() } : seen(),
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  if (!res.ok) {
    if (RESTARTING.has(res.status) && deploying()) throw new Error(RESTART_MSG)
    let detail = `${res.status} ${res.statusText}`
    try {
      const j = await res.json()
      if (j?.detail) detail = `${res.status} ${j.detail}`
    } catch {
      /* ignore */
    }
    throw new Error(detail)
  }
  window.dispatchEvent(new Event(CHANGED_EVENT))
  if (res.status === 204) return undefined as T
  return res.json()
}

// ---------------------------------------------------------------------------
// API client
// ---------------------------------------------------------------------------

export const api = {
  me: () => get<{ user: string; logout: string | null }>('/api/me'),
  deploy: {
    status: () => get<DeployStatus>('/api/deploy'),
    start: (commit: string, wait = true) => send<{ queued: unknown }>('/api/deploy', 'POST', { commit, wait }),
    force: (id: string, scope: 'chat' | 'workers') => send<{ forced: string }>('/api/deploy/force', 'POST', { id, scope }),
  },
  projects: () => get<ProjectInfo[]>('/api/projects'),
  leadAutopilot: {
    get: (project: string) => get<LeadAutopilot>(`/api/lead-autopilot/${project}`),
    set: (project: string, on: boolean) => send<LeadAutopilot>(`/api/lead-autopilot/${project}`, 'POST', { on }),
    setStart: (project: string, start: boolean) => send<LeadAutopilot>(`/api/lead-autopilot/${project}`, 'POST', { start }),
    setRelease: (project: string, release: boolean) => send<LeadAutopilot>(`/api/lead-autopilot/${project}`, 'POST', { release }),
  },
  inboxChannels: () => get<InboxChannel[]>('/api/inbox/channels'),
  setInboxChannel: (id: string, mode: InboxMode) =>
    send<{ id: string; mode: InboxMode }>(`/api/inbox/channels/${encodeURIComponent(id)}`, 'POST', { mode }),
  system: {
    containers: () => get<SystemContainers>('/api/system/containers'),
    logs: (name: string, tail = 200) =>
      get<{ container: string; lines: string[] }>(`/api/system/logs/${encodeURIComponent(name)}?tail=${tail}`),
    logStreamUrl: (name: string) => `/api/system/logs/${encodeURIComponent(name)}/stream`,
  },
  inbox: () => get<InboxItem[]>('/api/inbox'),
  chat: {
    channels: () => get<ChatChannel[]>('/api/chat/channels'),
    info: (c: string) => get<ChatChannel>(`/api/chat/${c}`),
    events: (c: string, after = 0, limit = 400) => get<ChatEvent[]>(`/api/chat/${c}/events?after=${after}&limit=${limit}`),
    streamUrl: (c: string, after: number) => `/api/chat/${c}/stream?after=${after}`,
    read: (c: string, seq: number) => send<{ read_seq: number }>(`/api/chat/${c}/read`, 'POST', { seq }),
    message: (c: string, body: { text: string; quote?: string | null; images?: { name: string; data: string }[] }) =>
      send<Record<string, unknown>>(`/api/chat/${c}/message`, 'POST', body),
    settings: (c: string, body: { backend?: string; model?: string; perm?: string }) =>
      send<ChatLive>(`/api/chat/${c}/settings`, 'POST', body),
    stop: (c: string) => send<{ stopped: boolean }>(`/api/chat/${c}/stop`, 'POST'),
    reset: (c: string) => send<{ ok: boolean }>(`/api/chat/${c}/reset`, 'POST'),
    autopilot: (c: string, on: boolean) => send<ChatAutopilot>(`/api/chat/${c}/autopilot`, 'POST', { on }),
    containers: (c: string) => get<ContainerUsage>(`/api/chat/${c}/containers`),
    pauseContainers: (c: string, on: boolean) =>
      send<ContainerPauseResult>(`/api/chat/${c}/containers/${on ? 'pause' : 'resume'}`, 'POST'),
    models: () => get<Record<'claude' | 'codex', { models?: CatalogModel[]; error?: string | null }>>('/api/chat-models'),
    // "Mit Agent lesen" on the Idee page: the project's lead reads the link and files an idea.
    idea: (body: { project: string; link: string; text?: string; note?: string }) =>
      send<{ channel: string }>('/api/chat/idea', 'POST', body),
    // "Prüfen" on an alert: opens the check chat (agent examines, recommends fix/delete).
    check: (c: string, seq: number) => send<{ channel: string }>(`/api/chat/${c}/check`, 'POST', { seq }),
    scouts: (project: string) =>
      get<{ id: string; role: string; lead: boolean; report: boolean; channel?: string | null; last_run: number | null; requested: boolean; running?: boolean }[]>(`/p/${project}/api/scouts`),
    runScout: (project: string, id: string) => send<{ requested: boolean }>(`/p/${project}/api/scouts/${id}/run`, 'POST'),
    newOptions: () => get<{ project: string; name: string; root: string; repos: string[] }[]>('/api/chat/new-options'),
    createCustom: (body: { project: string; repo: string; title: string; message?: string }) =>
      send<ChatChannel>('/api/chat/custom', 'POST', body),
    archive: (c: string, archived: boolean) =>
      send<{ archived: boolean; autopilot_off?: boolean }>(`/api/chat/${c}/archive`, 'POST', { archived }),
    delete: (c: string, body: { seqs?: number[]; all_alerts?: boolean; all?: boolean }) =>
      send<{ deleted: number[] }>(`/api/chat/${c}/delete`, 'POST', body),
    permission: (c: string, req: string, decision: 'once' | 'always' | 'deny') =>
      send<{ ok: boolean }>(`/api/chat/${c}/permission/${req}`, 'POST', { decision }),
    question: (c: string, req: string, answers: { selected: number[]; text?: string }[]) =>
      send<{ ok: boolean }>(`/api/chat/${c}/question/${req}`, 'POST', { answers }),
  },
  // Service channels: a program, not an agent, behind the channel.
  service: {
    channels: () => get<ServiceChannel[]>('/api/service-channels'),
    command: (c: string, body: { text: string; label?: string; button_seq?: number }) =>
      send<Record<string, unknown>>(`/api/service/${c}/command`, 'POST', body),
  },
  // Lead channel cards (Tasks v2): my tap runs the action on the channel's
  // project, then is recorded in the transcript via service.command.
  lead: {
    get: (project: string, id: number) => get<Task>(`/p/${project}/api/tasks/${id}`),
    actions: (project: string, id: number) => get<TaskActions>(`/p/${project}/api/tasks/${id}/actions`),
    summarize: (project: string, id: number) =>
      send<{ requested: boolean }>(`/p/${project}/api/tasks/${id}/summary/request`, 'POST'),
    skip: (project: string, id: number, seq: number) =>
      send<Task>(`/p/${project}/api/tasks/${id}/stages/${seq}/skip`, 'POST'),
    stop: (project: string, id: number) => send<Task>(`/p/${project}/api/tasks/${id}/stop`, 'POST'),
    resume: (project: string, id: number) => send<Task>(`/p/${project}/api/tasks/${id}/resume`, 'POST'),
    restore: (project: string, id: number) => send<Task>(`/p/${project}/api/tasks/${id}/restore`, 'POST'),
    start: (project: string, id: number, note?: string, moreStages?: number, complexity?: Complexity) =>
      send<Task>(`/p/${project}/api/tasks/${id}/plan`, 'POST',
        note || moreStages || complexity
          ? { note: note ?? '', more_stages: moreStages ?? 0, ...(complexity ? { complexity } : {}) } : undefined),
    park: (project: string, id: number) => send<Task>(`/p/${project}/api/tasks/${id}/backlog`, 'POST'),
    close: (project: string, id: number) => send<Task>(`/p/${project}/api/tasks/${id}/close`, 'POST'),
    create: (project: string, body: TaskCreateBody) => send<Task>(`/p/${project}/api/tasks`, 'POST', body),
    dismissWatchdog: (project: string, key: string) =>
      send<{ deleted: number; already?: number }>(`/p/${project}/api/watchdog/dismiss/${key}`, 'POST'),
    merge: (project: string, id: number, into: number) =>
      send<Task>(`/p/${project}/api/tasks/${id}/merge`, 'POST', { into }),
    // attempt: the question the card showed; the server refuses (409) once the stage asked anew.
    answer: (project: string, id: number, seq: number, text: string, attempt?: number) =>
      send<Task>(`/p/${project}/api/tasks/${id}/stages/${seq}/answer`, 'POST', { text, attempt }),
    option: (project: string, id: number, seq: number, attempt: number, index: number) =>
      send<Task>(`/p/${project}/api/tasks/${id}/stages/${seq}/answer-option`, 'POST', { index, attempt }),
    remove: (project: string, id: number) => send<void>(`/p/${project}/api/tasks/${id}`, 'DELETE'),
    done: (project: string, id: number) => send<Task>(`/p/${project}/api/tasks/${id}/done`, 'POST'),
    // seq: the pending stage the button was about (0 = none); 409 if another one is next by now.
    // ok: the red lines the button named (next:<id>:<seq>:costs+security).
    next: (project: string, id: number, seq: number, ok: string[] = []) =>
      send<Task>(`/p/${project}/api/tasks/${id}/stages/next`, 'POST', { seq, ok }),
    retry: (project: string, id: number, seq: number) =>
      send<Task>(`/p/${project}/api/tasks/${id}/stages/${seq}/retry`, 'POST'),
    apply: (project: string, id: number) => send<{ requested: boolean }>(`/p/${project}/api/tasks/${id}/apply`, 'POST'),
  },
  budget: {
    get: () => get<BudgetInfo>('/api/budget'),
    config: (c: Partial<BudgetConfig>) => send<BudgetInfo>('/api/budget/config', 'POST', c),
    probe: () => send<BudgetInfo>('/api/budget/probe', 'POST'),
  },
  claudeAuth: {
    status: (fresh = false) => get<ClaudeAuth>(`/api/claude-auth${fresh ? '?fresh=1' : ''}`),
    start: () => send<ClaudeLoginState>('/api/claude-auth/start', 'POST'),
    code: (id: string, code: string) => send<{ ok: boolean }>('/api/claude-auth/code', 'POST', { id, code }),
    cancel: () => send<{ ok: boolean }>('/api/claude-auth/cancel', 'POST'),
  },
  push: {
    key: () => get<{ key: string }>('/api/push/key'),
    subscribe: (sub: PushSubscriptionJSON) => send<{ subscriptions: number }>('/api/push/subscribe', 'POST', sub),
    test: (delay = 0) => send<Record<string, unknown>>('/api/push/test', 'POST', { delay }),
  },
  tasks: {
    list: (status?: TaskStatus) =>
      get<Task[]>(status ? `${P()}/api/tasks?status=${status}` : `${P()}/api/tasks`),
    board: (doneDays = 7) => get<TaskBoard>(`${P()}/api/tasks/board?done_days=${doneDays}`),
    get: (id: number) => get<Task>(`${P()}/api/tasks/${id}`),
    setComplexity: (id: number, complexity: Complexity) =>
      send<Task>(`${P()}/api/tasks/${id}/complexity`, 'POST', { complexity }),
    create: (body: TaskCreateBody) => send<Task>(`${P()}/api/tasks`, 'POST', body),
    update: (id: number, body: TaskUpdateBody) =>
      send<Task>(`${P()}/api/tasks/${id}`, 'PATCH', body),
    remove: (id: number) => send<void>(`${P()}/api/tasks/${id}`, 'DELETE'),
    refine: (id: number) => send<Task>(`${P()}/api/tasks/${id}/refine`, 'POST'),
    reopen: (id: number) => send<Task>(`${P()}/api/tasks/${id}/reopen`, 'POST'),
    backlog: (id: number) => send<Task>(`${P()}/api/tasks/${id}/backlog`, 'POST'),
    restore: (id: number) => send<Task>(`${P()}/api/tasks/${id}/restore`, 'POST'),
    close: (id: number, reason: string) => send<Task>(`${P()}/api/tasks/${id}/close`, 'POST', { reason }),
    markDone: (id: number) => send<Task>(`${P()}/api/tasks/${id}/done`, 'POST'),
    changes: (id: number) => get<TaskChanges>(`${P()}/api/tasks/${id}/changes`),
    apply: (id: number) => send<{ requested: boolean }>(`${P()}/api/tasks/${id}/apply`, 'POST'),
    reply: (id: number, text: string) =>
      send<Task>(`${P()}/api/tasks/${id}/reply`, 'POST', { text }),
    cost: (id: number) =>
      get<TaskCost>(`${P()}/api/tasks/${id}/cost`),
    workerDefaults: () => get<WorkerDefaults>(`${P()}/api/tasks/worker-defaults`),
    authError: (id: number) => get<{ required: boolean; kind?: string }>(`${P()}/api/tasks/${id}/auth-error`),
    claudeLoginStatus: () => get<ClaudeLoginState>(`${P()}/api/tasks/auth/claude`),
    startClaudeLogin: () => send<ClaudeLoginState>(`${P()}/api/tasks/auth/claude`, 'POST'),
    submitClaudeLoginCode: (id: string, code: string) =>
      send<{ ok: boolean }>(`${P()}/api/tasks/auth/claude/code`, 'POST', { id, code }),
    cancelClaudeLogin: (id: string) =>
      send<{ ok: boolean }>(`${P()}/api/tasks/auth/claude/cancel`, 'POST', { id }),
    // Live model catalog of both agent CLIs (see claude-agent/model_catalog.py).
    models: (refresh = false) =>
      get<ModelCatalog>(refresh ? `${P()}/api/tasks/models?refresh=1` : `${P()}/api/tasks/models`),
    // npm-upgrade both CLIs inside the bridge container, then re-read the catalog.
    upgradeClis: () =>
      send<{ ok: boolean; exit_code: number; log: string[]; catalog: ModelCatalog }>(`${P()}/api/tasks/models/upgrade`, 'POST'),
    // Stream kinds: 'refine' | 'execute' (simple mode), 'plan' and
    // 'stage_<seq>' (pipeline mode) — validated server-side.
    streamUrl: (id: number, kind: string) =>
      `${P()}/api/tasks/${id}/stream/${kind}`,
    // ---- Pipeline mode (role-based multi-stage runs) ----
    roles: () => get<RolesResponse>(`${P()}/api/tasks/roles`),
    stages: (id: number) => get<TaskStage[]>(`${P()}/api/tasks/${id}/stages`),
    plan: (id: number) => send<Task>(`${P()}/api/tasks/${id}/plan`, 'POST'),
    updatePlan: (id: number, body: PlanUpdateBody) =>
      send<Task>(`${P()}/api/tasks/${id}/plan`, 'PUT', body),
    nextStage: (id: number, seq: number, ok: string[] = []) => send<Task>(`${P()}/api/tasks/${id}/stages/next`, 'POST', { seq, ok }),
    answerStage: (id: number, seq: number, text: string) =>
      send<Task>(`${P()}/api/tasks/${id}/stages/${seq}/answer`, 'POST', { text }),
    skipStage: (id: number, seq: number) =>
      send<Task>(`${P()}/api/tasks/${id}/stages/${seq}/skip`, 'POST'),
    retryStage: (id: number, seq: number) =>
      send<Task>(`${P()}/api/tasks/${id}/stages/${seq}/retry`, 'POST'),
    setAutopilot: (id: number, level: AutopilotLevel) =>
      send<Task>(`${P()}/api/tasks/${id}/autopilot`, 'POST', { level }),
    stop: (id: number) => send<Task>(`${P()}/api/tasks/${id}/stop`, 'POST'),
    resume: (id: number) => send<Task>(`${P()}/api/tasks/${id}/resume`, 'POST'),
    containers: (id: number) => get<ContainerUsage>(`${P()}/api/tasks/${id}/containers`),
    pauseContainers: (id: number, on: boolean) =>
      send<ContainerPauseResult>(`${P()}/api/tasks/${id}/containers/${on ? 'pause' : 'resume'}`, 'POST'),
  },}

// ---------------------------------------------------------------------------
// Projects / inbox
// ---------------------------------------------------------------------------

export interface BudgetConfig {
  reserve_pct: number
  early_lead_pct: number
  release_hours: number
  five_hour_max: number
  user_active_minutes: number
  paused: boolean
}

export interface BudgetDecision {
  allowed: boolean
  reason: string
  week_used: number | null
  week_target: number | null
  week_resets_at: number | null
  five_hour_used: number | null
  five_hour_resets_at: number | null
  sample_age_s: number | null
  reserve_released: boolean
}

export interface BudgetSample {
  ts: number
  source: string
  five_hour: { util: number; resets_at: number | null } | null
  seven_day: { util: number; resets_at: number | null } | null
}

export interface BudgetInfo {
  decision: BudgetDecision
  config: BudgetConfig
  latest: BudgetSample | null
  history?: BudgetSample[]
}

export interface ClaudeAuth {
  logged_in: boolean | null
  method?: string | null
  email?: string | null
  error?: string
  login: ClaudeLoginState
}

export interface ProjectInfo {
  id: string
  name: string
  worker: string
  tasks: boolean
  channels: { id: string; label: string }[]
}

// ---- Chat -------------------------------------------------------------------

export interface ChatAutopilot {
  allowed: boolean
  on: boolean
  rounds: number
  since: number | null
  holdout_from: string | null
  wait: string | null
  journal: string
}

/** The lead's autopilot (closes finished tasks, repeats cut-off test runs): switch, trial, record. */
export interface LeadAutopilot {
  on: boolean
  note: string
  max_closes: number
  /** Starts clearly needed ideas by itself; own switch, needs `on`. */
  start?: { on: boolean; note: string; today: number; per_day: number; running: number; live_data?: boolean; max_level?: Complexity }
  /** Rolls out by itself what passed every check; null = not in this project. */
  release?: { on: boolean; note: string; today: number; per_day: number; hold: string
    waiting: { task: number; title: string; reasons: string[]; hold?: string }[] } | null
  /** Rolling out only on trial: what it would have done; null = no trial here. */
  release_trial?: { would: number; good: number; bad: number; left: number
    log: { ts: number; task: number; title: string; reasons: string[]; ok: boolean | null }[] } | null
  trial: { cases: number; needed: number; objections: number[] }
  /** Trial only: what it would have answered to stopped tasks, next to what I did. */
  answers?: { same: number; different: number; unclear: number; open: number; void: number; left: number
    log: { ts: number; task: number; title: string; guess: string; did: string | null; same: boolean | null }[] }
  log: { ts: number; event: 'closed' | 'failed' | 'reopened' | 'switch' | 'retest' | 'started' | 'start_failed' | 'start_switch'
    | 'releasing' | 'released' | 'release_failed' | 'release_held' | 'release_switch' | 'stuck'; n?: number; task?: number; title?: string; on?: boolean; error?: string }[]
}

export interface ChatLive {
  id: string
  project: string
  label: string
  cwd: string
  backend: 'claude' | 'codex'
  model: string | null
  model_override: string | null
  active_model: string | null
  perm: string
  busy: boolean
  bg_tasks?: number
  bg_detached?: number
  session: string | null
  autopilot?: ChatAutopilot
  defaults: { backend: string; claude_model: string | null; codex_model: string | null; perm: string }
}

export interface ChatChannel {
  id: string
  project: string
  label: string
  cwd: string
  lead?: boolean
  task_id?: number | null   // task chat (Tasks v2)
  // Task chat: the task's status; working = the task worker is busy with it.
  // applying = an "Übernehmen" under way (the status stays "done" meanwhile).
  task?: { status: TaskStatus; working: boolean; applying?: 'queued' | 'conflict' | 'tests' | 'running' | null } | null
  check_of?: string | null  // check chat: "<source channel>:<alert seq>"
  custom?: boolean          // own chat the user opened for a repo
  browser?: string | null   // live view link of the project's persistent browser
  archived?: boolean        // hidden from the list, transcript kept
  last_seq: number
  read_seq: number
  unread: number
  last_ts: string | null
  preview: string | null
  open_requests: number
  live: ChatLive | null
}

export interface ChatQuestion {
  question: string
  header: string
  multi: boolean
  options: { label: string; description: string }[]
}

export interface ServiceButton { label: string; data: string; confirm?: string }
export interface TaskAction extends ServiceButton { kind: 'primary' | 'secondary' | 'danger' }
export interface TaskActions { task: BoardTask & { chat_archived?: boolean }; actions: TaskAction[] }
export interface ServiceChannel { id: string; menu: [string, string][] }

export interface ChatEvent {
  seq: number
  ts: string
  type: 'user' | 'assistant' | 'tool_use' | 'tool_result' | 'bg' | 'permission' | 'question'
    | 'resolved' | 'alert' | 'system' | 'error' | 'busy' | 'turn_end' | 'command'
  buttons?: ServiceButton[][] | null   // alert from a service channel
  label?: string | null                // command: the tapped button's label
  button_seq?: number | null           // command: the message the button was under
  text?: string
  author?: string | null               // task chat: the stage agent that wrote it
  data?: string | null                 // resolved card marker: the button's data
  quote?: string | null
  images?: string[] | null
  name?: string
  error?: boolean
  req_id?: string
  tool?: string
  title?: string | null
  detail?: string
  blocked_path?: string | null
  rules?: string[]
  can_always?: boolean
  questions?: ChatQuestion[]
  outcome?: string
  source?: string | null
  busy?: boolean
  auth?: boolean
  // bg events: the background task, its change, how many the agent still waits for
  task?: string
  state?: 'started' | 'done' | 'detached' | null
  running?: number
  detached?: number   // still running, but the agent does not wait for them
}

// Something that waits for me: a task (or one of its stages) in a state
// only a human click resolves. See backend inbox.py.
export interface InboxItem {
  project: string
  project_name: string
  // Where tapping the item goes (task or chat channel).
  link: string
  key: string
  channel?: string
  // Transcript seq of a chat alert (lets the inbox delete it).
  seq?: number
  // Grouped repeats of the same alert: all their seqs and how many.
  seqs?: number[]
  count?: number
  task_id: number | null
  title: string
  status: TaskStatus
  reason: string
  // 'question' | 'approval' | 'problem' | 'review'
  kind: string
  detail: string | null
  updated_at: string
  prio: TaskPrio
  browser?: string  // takeover request: live view link
}

// ---------------------------------------------------------------------------
// Tasks
// ---------------------------------------------------------------------------

export type TaskStatus =
  | 'new' | 'refining' | 'refined' | 'done' | 'failed' | 'limit_reached' | 'backlog' | 'closed'
  // pipeline mode
  | 'planning' | 'plan_ready' | 'running' | 'awaiting_input' | 'blocked'
export type TaskPrio = 1 | 2 | 3 // 1=high, 2=normal, 3=low

export interface ClaudeLoginState {
  id?: string
  status: 'idle' | 'starting' | 'awaiting_code' | 'verifying' | 'success' | 'failed' | 'expired' | 'cancelled'
  message?: string
  url?: string | null
  expires_at?: number
}

export interface Task {
  id: number
  title: string
  details: string
  prio: TaskPrio
  repos: string[]
  status: TaskStatus
  created_at: string
  updated_at: string
  refined_spec: string | null
  execute_summary: string | null
  error: string | null
  session_id?: string | null
  // Which agent backend minted session_id. A Codex thread can't be resumed
  // by the Claude SDK, so the worker starts a fresh turn on a mismatch.
  session_backend?: AgentBackend | null
  pending_reply?: string | null
  // 'refine' | 'execute' | 'plan' | 'stage_<seq>' — which run was in flight
  // when limit_reached / failed was set (Retry dispatch hint).
  last_busy_kind?: string | null
  // Self-started task whose plan touches a red line the user has not let through yet.
  red_lines_open?: string[]
  red_lines_text?: string
  // Found in the change itself (new address, legal text …), also what was let through before.
  change_contains?: string
  // Per-task model overrides. null/'' = use worker env default
  // (WORKER_REFINE_MODEL / WORKER_EXECUTE_MODEL). The model ID also picks
  // the agent backend — see MODEL_OPTIONS in pages/Tasks.tsx.
  refine_model?: string | null
  execute_model?: string | null
  // Model for the orchestrator's plan / re-plan runs (pipeline mode).
  plan_model?: string | null
  // Pipeline mode (see components/tasks/PipelinePanel.tsx). Absent/simple
  // for every task that never clicked "Plan (pipeline)".
  mode?: TaskMode
  plan?: TaskPlan
  autopilot?: AutopilotLevel
  round_count?: number
  budget_usd?: number | null
  stop_reason?: string | null
  // Budget pacer / wait period parked autopilot here (NULL = not paused).
  paused_reason?: string | null
  // The user's own pause (container button): no new stage until resumed.
  user_paused_at?: string | null
  // Tasks v2 lead: recommended for start ("Zur Freigabe") and why / park reason.
  proposed_at?: string | null
  lead_note?: string | null
  // 'outside' = grew out of what users wrote; the autopilot never starts it.
  origin?: 'outside' | null
  user_summary?: string | null
  // low/medium/high -> model per role tier (src/agent_team/complexity.py);
  // note = who estimated it and why; by = 'user' once the user chose.
  complexity?: Complexity | null
  complexity_note?: string | null
  complexity_by?: string | null
}

export type Complexity = 'low' | 'medium' | 'high'

// GET /api/tasks/board: open tasks + recently done, with stage progress.
export interface BoardStage { seq: number; index: number; role: string; label: string; status: StageStatus; confirm: boolean }
export interface TaskBoardInfo {
  stages: { done: number; total: number; current: BoardStage | null } | null
  pending_apply: boolean
}
export type BoardTask = Task & { board?: TaskBoardInfo }
export interface TaskBoard { tasks: BoardTask[]; counts: Partial<Record<TaskStatus, number>>; lead_channel: string | null }

// The task's own branch (worker/workspace.py); state null = ran in the live checkout.
export interface TaskBranchRepo { base?: string; ahead?: number; behind?: number; stat?: string; dirty?: boolean; error?: string }
export interface TaskChanges {
  state: { branch: string; workspace: string; pending: boolean; repos: Record<string, TaskBranchRepo>;
           applied?: string[]; applied_at?: string } | null
  diff: string
}

export interface TaskCreateBody {
  title: string
  details?: string
  prio?: TaskPrio
  repos?: string[]
  refine_model?: string
  execute_model?: string
  plan_model?: string
}

export interface TaskUpdateBody {
  title?: string
  details?: string
  prio?: TaskPrio
  repos?: string[]
  refine_model?: string
  execute_model?: string
  plan_model?: string
}

export interface TaskCostRun {
  ts: string | null
  kind: string // 'refine' | 'execute' | 'plan' | 'stage_<seq>'
  cost_usd: number
  priced?: boolean
  tokens?: number | null
  backend?: AgentBackend | null
  duration_ms: number | null
  num_turns: number | null
}

export interface TaskCost {
  total_usd: number
  runs_count: number
  runs: TaskCostRun[]
  // input+output tokens over all runs (Codex has no $ figure unless the
  // worker has WORKER_CODEX_PRICES; tokens are always there).
  total_tokens?: number
  // Runs that happened but carry no $ figure — real work the total does
  // not account for.
  unpriced_runs?: number
  unpriced_kinds?: string[]
}

export type AgentBackend = 'claude' | 'codex'

// GET /api/tasks/models — what the agent CLIs in the bridge container can
// run right now. `models` entries with `disabled` are placeholders for
// generations the installed CLI is too old for (hint says which version).
export interface CatalogModel {
  value: string
  label: string
  description: string
  disabled: boolean
  hint: string
  backend: AgentBackend
  aliases?: string[]
}

export interface CatalogSide {
  cli_version: string | null
  latest_version: string | null
  update_available: boolean
  models: CatalogModel[]
  error: string | null
}

export interface ModelCatalog {
  generated_at: string | null
  claude: CatalogSide & { aliases: Record<string, string>; default_resolved: string | null }
  codex: CatalogSide & { fetched_at: string | null }
  error: string | null
  cached?: boolean
}

export interface WorkerDefaults {
  container: string
  container_running: boolean
  // Resolved model IDs (after the WORKER_REFINE_MODEL || WORKER_MODEL
  // cascade). null = no env override; the worker falls back to the
  // CLI's built-in default.
  refine: string | null
  execute: string | null
  // TASKS_AGENT_BACKEND — the fallback for tasks with no model override.
  backend: AgentBackend
  // What the env defaults resolve to once the model ID is accounted for
  // (a gpt-* WORKER_REFINE_MODEL runs on Codex whatever the env says).
  refine_backend: AgentBackend
  execute_backend: AgentBackend
  // Orchestrator (pipeline plan runs): WORKER_ORCHESTRATOR_MODEL or the
  // role default, and the backend it resolves to.
  plan: string | null
  plan_backend: AgentBackend
  error: string | null
}

// ---------------------------------------------------------------------------
// Tasks — pipeline mode (role-based multi-stage runs)
// ---------------------------------------------------------------------------

export type TaskMode = 'simple' | 'pipeline'
// Tasks v2: off = jede Stufe bestätigen, full-bots = läuft bis zur Freigabe
export type AutopilotLevel = 'off' | 'full-bots'
export type StageKind = 'advise' | 'implement'
export type StageStatus = 'pending' | 'running' | 'awaiting_input' | 'done' | 'failed' | 'skipped'
export type StageVerdict = 'pass' | 'fail' | 'needs_input' | 'blocked' | 'wait'

export interface StageFinding {
  id: string
  severity: 'high' | 'med' | 'low' | string
  text: string
  resolved: boolean
  // The text is a step that only the user can do.
  by_user?: boolean
}

export interface TaskStage {
  id: number
  task_id: number
  seq: number
  role: string
  kind: StageKind
  goal: string
  status: StageStatus
  attempt: number
  model: string | null
  session_id: string | null
  session_backend: AgentBackend | null
  output: string | null
  verdict: StageVerdict | null
  summary: string | null
  findings: StageFinding[]
  questions: string[]
  options?: string[]
  // What explains the question: the matter in plain words, and per option
  // (same order) what happens then; empty when the stage did not say.
  background?: string
  option_details?: string[]
  // What only the user can do before an option is true (same order, "" = nothing).
  option_steps?: string[]
  pending_answer: string | null
  cost_usd: number
  // true when the run carried a $ figure (Claude always; Codex only with a
  // price table). Unpriced stages show their tokens instead.
  metered: boolean
  tokens: number | null
  duration_ms: number | null
  num_turns: number | null
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  updated_at: string
}

export interface TaskPlan {
  exit_criteria: string[]
  max_rounds: number
  max_stages: number
  rationale: string
  // Orchestrator's proposal for a brand-new sub-repo (when nothing fits).
  new_repo?: { name: string; based_on?: string; reason?: string } | null
  // Steps no stage can do: the user does them.
  user_steps?: string[]
}

export interface AgentRole {
  id: string
  label: string
  description: string
  kind: StageKind
  default_model: string | null
  is_stage: boolean
}

export interface RolesResponse {
  roles: AgentRole[]
  gate_roles: string[]
  live_bot_repos: string[]
  // The project's sub-repos (team.yaml `repos`).
  repos: string[]
  // team.yaml `repo_prefix` ("" = none), stripped when repo names are shown.
  repo_prefix?: string
  autopilot_levels: AutopilotLevel[]
  defaults: { max_rounds: number; max_stages: number }
}

export interface PlanUpdateBody {
  stages: { role: string; goal: string; model: string | null }[]
  exit_criteria?: string[]
  max_rounds?: number
  max_stages?: number
  budget_usd?: number | null
}

// Deploy button (settings): state written by the host-side deployer.
export interface DeployStatus {
  enabled: boolean
  pending?: { branch: string; head: string; head_subject: string; deployed: string | null
    commits: { sha: string; author: string; subject: string }[]; files: string[] } | null
  job?: { id: string; by: string; commit: string; state: 'running' | 'done' | 'failed'
    started: number; finished?: number; log: string[]
    services?: Record<string, { state: 'old' | 'waiting' | 'starting' | 'new'; on?: string[]; careful?: boolean; latest?: number | null }> } | null
  queued?: { id: string; by: string; commit: string; ts: number } | null
  updated?: number
  error?: string | null
  services?: string[]
  busy?: { kind: 'chat' | 'task' | 'unknown'; id: string; label: string; project: string }[]
}

export interface SystemContainer {
  name: string
  group: string
  compose_project: string | null
  service: string | null
  state: string | null
  status: string | null
  image: string | null
}

export interface SystemContainers {
  groups: { id: string; label: string }[]
  containers: SystemContainer[]
}

export type InboxMode = 'important' | 'all' | 'none'

export interface InboxChannel {
  id: string
  label: string
  project: string
  project_name: string
  mode: InboxMode
}

export interface ContainerInfo {
  name: string
  status: string
  started_at?: number | null
  cpu_cores: number
  mem_mb: number
  mem_limit_mb: number
}

export interface ContainerUsage {
  available: boolean
  paused_at?: number | null
  /** Tasks only: ISO time of the user's pause, null when not paused. */
  user_paused_at?: string | null
  count?: number
  running?: number
  paused?: number
  cpu_cores?: number
  mem_mb?: number
  mem_limit_mb?: number
  containers?: ContainerInfo[]
}

export interface ContainerPauseResult {
  done: string[]
  skipped: { name: string; reason: string }[]
  paused: { at: number } | null
}

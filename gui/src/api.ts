import type {
  AgentActionResponse, AgentsResponse, BenchmarkLatestResponse, JevStatusResponse, JevTracksResponse,
  AuditRecord, Extraction, Meta, Overview, RuleRecord,
  SessionEvent, SessionSummary, UploadResult, ReviewFromTradeResponse, ReviewAgent,
  PluginDetailResponse,
  PluginMarketResponse, PluginInstallRequest, PluginInstallResponse,
  PluginProbeResponse, PluginUninstallResponse,
  BacktestRunDetail, BacktestRuns, MarketBars, MarketProviders, Playbook,
  Playbooks, ReplaySession, TraderAccounts, TraderBreakdown, TraderBreakdownMap,
  TraderCalendar, TradeLogDetail, TraderHealth, TraderImportResult, TraderMeta,
  TraderSummaryEnvelope, TraderTrades, MistakeResponse, EdgeResponse,
  ConnectionsResponse, ConnectionManifest, ConnectionAccount, ConnectionStatus, Preferences, InsightPatternsResponse,
  BlotterCheckup, V2GovernanceStatus,
} from './types';

let activeAccountId = '';
export function setTraderAccountScope(accountId: string): void { activeAccountId = accountId; }
export function getTraderAccountScope(): string { return activeAccountId; }
function withAccount(params: Record<string, unknown> = {}): Record<string, unknown> {
  return activeAccountId && !params.account_id ? { ...params, account_id: activeAccountId } : params;
}

// Every call goes to the local service on 127.0.0.1. There is no telemetry and
// no third-party endpoint anywhere in this file.
//
// Why the API base is derived rather than written as a bare '/api': a hosted
// deployment publishes the product under a path prefix (nginx maps
// /trader/ to the app). A request for the absolute '/api/trader/health' leaves
// that prefix, matches the proxy's default location, and 404s — the interface
// would load its shell and then fail every call. Resolving against the current
// document instead keeps the calls inside whatever prefix the app was served
// under, and still resolves to '/api/...' when the app is served at the root
// (the local single-user case), so both deployments work from one build.

function apiUrl(path: string): string {
  const base = document.baseURI || window.location.href;
  return new URL(path.replace(/^\//, ''), base).toString();
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(apiUrl(path), {
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
  });
  const text = await response.text();
  let payload: any = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    throw Object.assign(new Error(text.slice(0, 300) || 'invalid response'), { status: response.status });
  }
  if (!response.ok) {
    throw Object.assign(new Error(payload?.error || 'request failed: ' + response.status), { status: response.status });
  }
  return payload as T;
}

// Legacy workbenches may not serve the optional v2 reads.
async function readV2<T>(path: string, signal?: AbortSignal): Promise<T | null> {
  try {
    const result = await request<T>(path, { signal });
    return result && typeof result === 'object' && 'schema_version' in result ? result : null;
  } catch (error) {
    if (apiStatus(error) === 404) return null;
    throw error;
  }
}

export function apiStatus(error: unknown): number | undefined {
  return error instanceof Error && 'status' in error && typeof error.status === 'number'
    ? error.status : undefined;
}

export const v2 = {
  blotterCheckup: (signal?: AbortSignal) => readV2<BlotterCheckup>('/api/v2/blotter-checkup', signal),
  runBlotterCheckup: (payload: { filename: string; content_base64: string; market: string } | { use_workspace: true }) =>
    request<BlotterCheckup>('/api/v2/blotter-checkup', { method: 'POST', body: JSON.stringify(payload) }),
  governanceStatus: (signal?: AbortSignal) => readV2<V2GovernanceStatus>('/api/v2/governance-status', signal),
  abortShadow: (payload: { session_id: string; actor: string; note: string }) =>
    request<unknown>('/api/v2/shadow/abort', { method: 'POST', body: JSON.stringify(payload) }),
};

// The trader product lives under /api/trader/* on the same local service, so
// one process serves the review workbench and the journal. The route list is
// frozen by the backend task; the calls below mirror it one-for-one.
export const trader = {
  health: () => request<TraderHealth>('/api/trader/health'),
  meta: () => request<TraderMeta>('/api/trader/meta'),

  marketProviders: () => request<MarketProviders>('/api/trader/market/providers'),
  marketBars: (params: {
    provider: string; symbol: string; interval: string;
    start?: string; end?: string; limit?: number;
  }) => request<MarketBars>('/api/trader/market/bars?' + new URLSearchParams(clean(params)).toString()),

  trades: (params: {
    account_id?: string; symbol?: string; from?: string; to?: string;
    limit?: number; offset?: number;
  } = {}) => request<TraderTrades>('/api/trader/trades?' + new URLSearchParams(clean(withAccount(params))).toString()),
  trade: (roundTripId: string) =>
    request<TradeLogDetail>('/api/trader/trades/' + encodeURIComponent(roundTripId)),
  /** Writes fills into the tenant journal. Send rows, or raw CSV text. */
  importTrades: (payload: {
    rows?: Array<Record<string, unknown>>;
    content?: string;
    format?: string;
    account_id?: string;
  }) => request<TraderImportResult>('/api/trader/trades/import', {
    method: 'POST', body: JSON.stringify(payload),
  }),

  accounts: () => request<TraderAccounts>('/api/trader/accounts'),
  createAccount: (payload: {
    name: string; broker?: string; currency?: string; initial_balance?: number;
  }) => request<{ account: TraderAccounts['accounts'][number]; safety: string }>('/api/trader/accounts', {
    method: 'POST', body: JSON.stringify(payload),
  }),

  // The summary route nests its metrics under `summary`, beside the ledger
  // counts and status. Unwrapping here keeps a caller reading the metrics
  // directly, and the counts ride along on the returned object so the shell can
  // report how many executions the journal holds without a second request.
  summary: (params: { from?: string; to?: string; account_id?: string } = {}) =>
    request<TraderSummaryEnvelope>('/api/trader/analytics/summary?' + new URLSearchParams(clean(withAccount(params))).toString())
      .then((envelope) => ({ ...envelope.summary, counts: envelope.counts })),
  breakdown: (params: { dimension: string; from?: string; to?: string; account_id?: string }) =>
    request<unknown>('/api/trader/analytics/breakdown?' + new URLSearchParams(clean(withAccount(params))).toString()).then((payload) => normalizeBreakdown(payload, params.dimension)),
  // An unnamed dimension asks the same route for every group at once, which is
  // the shape the grouping view renders. The named form above stays for the
  // callers that want one dimension.
  // The refresh flag asks the server to reconcile symbol names against the live
  // quote feed before grouping, which is how a rename or an ST change lands.
  breakdownAll: (params: { from?: string; to?: string; refresh?: string } = {}) =>
    request<TraderBreakdownMap>('/api/trader/analytics/breakdown?' + new URLSearchParams(clean(withAccount(params))).toString()),
  calendar: (params: { year: number; month: number; account_id?: string }) =>
    request<TraderCalendar>('/api/trader/calendar?' + new URLSearchParams(clean(withAccount(params))).toString()),

  playbooks: () => request<unknown>('/api/trader/playbooks?' + new URLSearchParams(clean(withAccount())).toString()).then(normalizePlaybooks),

  // The two insight reads. Each returns clusters rather than rows of trades, and
  // each names how it was found, so a caller can show the trigger beside the
  // number instead of asking the reader to trust a list.
  insightMistakes: (params: { from?: string; to?: string; account_id?: string } = {}) =>
    request<unknown>('/api/trader/insight/mistakes?' + new URLSearchParams(clean(withAccount(params))).toString()).then(normalizeMistakes),
  insightEdges: (params: { from?: string; to?: string; account_id?: string } = {}) =>
    request<unknown>('/api/trader/insight/edges?' + new URLSearchParams(clean(withAccount(params))).toString()).then(normalizeEdges),
  insightPatterns: (params: { from?: string; to?: string; account_id?: string } = {}) =>
    request<InsightPatternsResponse>('/api/trader/insight/patterns?' + new URLSearchParams(clean(withAccount(params))).toString()),
  decidePattern: (payload: { pattern_id: string; action: 'confirm' | 'reject' | 'rename'; label?: string; playbook_id?: string }) =>
    request<{ status: string; decision: Record<string, unknown>; safety: string }>('/api/trader/insight/patterns/decisions', {
      method: 'POST', body: JSON.stringify(payload),
    }),

  createPlaybook: (payload: Partial<Playbook> & { name: string }) =>
    request<{ playbook: Playbook; safety: string }>('/api/trader/playbooks', {
      method: 'POST', body: JSON.stringify(payload),
    }),

  runBacktest: (payload: { strategy: Record<string, unknown>; provider?: string; symbol?: string; interval?: string;
    start?: string; end?: string; initial_cash?: number; fees_bps?: number }) =>
    request<BacktestEnvelope>('/api/trader/backtest/run', { method: 'POST', body: JSON.stringify(payload) }).then(normalizeBacktest),
  backtestRuns: () => request<BacktestRuns>('/api/trader/backtest/runs'),
  backtestRun: (runId: string) =>
    request<BacktestEnvelope>('/api/trader/backtest/runs/' + encodeURIComponent(runId)).then(normalizeBacktest),

  createReplaySession: (payload: { provider: string; symbol: string; interval: string;
    start?: string; end?: string; limit?: number; notes?: string; mode?: 'review' | 'training'; initial_cash?: number; account_id?: string; fills?: unknown[] }) =>
    request<ReplayEnvelope>('/api/trader/replay/sessions', { method: 'POST', body: JSON.stringify(withAccount(payload)) }).then(normalizeReplay),
  replaySession: (sessionId: string) =>
    request<ReplayEnvelope>('/api/trader/replay/sessions/' + encodeURIComponent(sessionId)).then(normalizeReplay),
  replaySessions: () => request<{ sessions: unknown[] }>('/api/trader/replay/sessions').then((payload) => ({ ...payload, sessions: payload.sessions.map((item) => normalizeReplay(item as ReplayEnvelope)) })),
  replayAction: (sessionId: string, payload: Record<string, unknown>) =>
    request<ReplayEnvelope>('/api/trader/replay/sessions/' + encodeURIComponent(sessionId) + '/actions', { method: 'POST', body: JSON.stringify(payload) }).then(normalizeReplay),
};

export const api = {
  meta: () => request<Meta>('/api/meta'),
  overview: (params: { portfolio_id?: string; year?: number; month?: number } = {}) =>
    request<Overview>('/api/overview?' + new URLSearchParams(clean(params)).toString()),
  rules: () => request<{ rules: RuleRecord[] }>('/api/rules'),
  // Promotion is the one rule-library write, and it is deliberately a separate
  // call with an explicit note: the server refuses a champion row without a
  // written human confirmation, so the note is not an optional field here.
  promoteRule: (ruleId: string, note: string) =>
    // The response carries the promoted rule in the same shape as one entry of
    // the list, so the view can render it without a second fetch.
    request<{ rule: RuleRecord; promotion_note: string; safety: string }>(
      '/api/rules/' + encodeURIComponent(ruleId) + '/promote',
      { method: 'POST', body: JSON.stringify({ note }) },
    ),
  plugins: () => request<Record<string, any>>('/api/plugins'),
  pluginMarket: () => request<PluginMarketResponse>('/api/plugins/market'),
  pluginInstall: (req: PluginInstallRequest) =>
    request<PluginInstallResponse>('/api/plugins/install', {
      method: 'POST', body: JSON.stringify(req),
    }),
  pluginProbe: (pluginId: string) =>
    request<PluginProbeResponse>('/api/plugins/probe', {
      method: 'POST', body: JSON.stringify({ plugin_id: pluginId }),
    }),
  pluginUninstall: (pluginId: string) =>
    request<PluginUninstallResponse>('/api/plugins/uninstall', {
      method: 'POST', body: JSON.stringify({ plugin_id: pluginId }),
    }),
  enablePlugin: (pluginId: string) =>
    request<{ status: string; plugin: any; safety: string }>('/api/plugins/enable', {
      method: 'POST', body: JSON.stringify({ plugin_id: pluginId }),
    }),
  disablePlugin: (pluginId: string) =>
    request<{ status: string; plugin: any; safety: string }>('/api/plugins/disable', {
      method: 'POST', body: JSON.stringify({ plugin_id: pluginId }),
    }),
  pluginDetail: (pluginId: string) =>
    request<PluginDetailResponse>('/api/plugins/detail?plugin_id=' + encodeURIComponent(pluginId)),
  reloadPlugins: () =>
    request<{ status: string; safety: string }>('/api/plugins/reload', {
      method: 'POST', body: JSON.stringify({}),
    }),
  openConfigFile: () =>
    request<{ status: string; path?: string; error?: string; safety: string }>('/api/settings/open-file', {
      method: 'POST', body: JSON.stringify({}),
    }),
  documents: (params: { portfolio_id?: string } = {}) =>
    request<{ documents: Overview['recent_documents'] }>('/api/documents?' + new URLSearchParams(clean(params)).toString()),
  settings: () => request<Record<string, any>>('/api/settings'),
  updateSettings: (payload: Record<string, unknown>) =>
    request<Record<string, any>>('/api/settings', { method: 'POST', body: JSON.stringify(payload) }),
  addProvider: (payload: Record<string, unknown>) =>
    request<Record<string, any>>('/api/settings/providers', { method: 'POST', body: JSON.stringify(payload) }),
  updateProvider: (providerId: string, payload: Record<string, unknown>) =>
    request<Record<string, any>>('/api/settings/providers/' + encodeURIComponent(providerId), {
      method: 'POST', body: JSON.stringify(payload),
    }),
  removeProvider: (providerId: string) =>
    request<Record<string, any>>('/api/settings/providers/' + encodeURIComponent(providerId) + '/remove', {
      method: 'POST', body: JSON.stringify({}),
    }),
  discoverModels: (payload: Record<string, unknown>) =>
    request<{ models: string[] }>('/api/settings/discover', { method: 'POST', body: JSON.stringify(payload) }),
  // Reconcile the declared model list against the live endpoint. Answers "is
  // this model list still true?" without ever deleting a configured model.
  checkModels: (providerId: string, payload: Record<string, unknown> = {}) =>
    request<Record<string, any>>(
      '/api/settings/providers/' + encodeURIComponent(providerId) + '/check-models',
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  testProvider: (payload: Record<string, unknown>) =>
    request<Record<string, any>>('/api/settings/test', { method: 'POST', body: JSON.stringify(payload) }),
  audit: (limit = 50) => request<{ audits: AuditRecord[] }>('/api/audit?limit=' + limit),
  doctor: () => request<Record<string, any>>('/api/doctor'),
  governance: () => request<Record<string, any>>('/api/governance'),
  requestStrategyPromotion: (strategyId: string) =>
    request<Record<string, any>>('/api/governance/strategies/' + encodeURIComponent(strategyId) + '/promote', {
      method: 'POST', body: JSON.stringify({}),
    }),
  confirmStrategyPromotion: (promotionId: string, note: string) =>
    request<Record<string, any>>('/api/governance/promotions/' + encodeURIComponent(promotionId) + '/confirm', {
      method: 'POST', body: JSON.stringify({ note }),
    }),

  upload: (payload: { file_name: string; media_type: string; content_base64: string; portfolio_id?: string }) =>
    request<UploadResult>('/api/import/upload', { method: 'POST', body: JSON.stringify(payload) }),
  commitImport: (payload: Record<string, unknown>) =>
    request<Record<string, any>>('/api/import/commit', { method: 'POST', body: JSON.stringify(payload) }),
  addManualFill: (payload: Record<string, unknown>) =>
    request<Record<string, any>>('/api/import/manual', { method: 'POST', body: JSON.stringify(payload) }),

  sessions: () => request<{ sessions: SessionSummary[] }>('/api/assistant/sessions'),
  reviewAgents: () => request<{ agents: ReviewAgent[]; safety: string }>('/api/assistant/agents'),
  setReviewAgent: (agentId: string, enabled: boolean) => request<{ agent: ReviewAgent; safety: string }>(
    '/api/assistant/agents/' + encodeURIComponent(agentId) + '/' + (enabled ? 'enable' : 'disable'),
    { method: 'POST', body: JSON.stringify({}) },
  ),
  reviewAgentDefault: () => request<{ default: { agent_id?: string | null; preset_id?: string | null } | null; safety: string }>('/api/assistant/agent-default'),
  setReviewAgentDefault: (payload: { agent_id: string | null; preset_id?: string | null }) => request<{ default: Record<string, unknown>; safety: string }>(
    '/api/assistant/agent-default', { method: 'POST', body: JSON.stringify(payload) },
  ),
  createSession: (payload: Record<string, unknown>) =>
    request<{ session: SessionSummary }>('/api/assistant/sessions', { method: 'POST', body: JSON.stringify(payload) }),
  reviewFromTrade: (payload: {
    round_trip_id: string;
    session_id?: string | null;
    agent_id?: string | null;
    preset_id?: string | null;
    locale?: string;
    account_id?: string;
  }) => request<ReviewFromTradeResponse>('/api/assistant/reviews/from-trade', {
    method: 'POST', body: JSON.stringify(withAccount(payload)),
  }),
  sessionDetail: (id: string, afterSeq = 0) =>
    request<{ session: SessionSummary; events: SessionEvent[] }>(
      '/api/assistant/sessions/' + encodeURIComponent(id) + '?after_seq=' + afterSeq,
    ),
  updateSession: (id: string, payload: Record<string, unknown>) =>
    request<{ session: SessionSummary }>('/api/assistant/sessions/' + encodeURIComponent(id), {
      method: 'POST', body: JSON.stringify(payload),
    }),
  forkSession: (id: string, payload: Record<string, unknown> = {}) =>
    request<{ session: SessionSummary }>('/api/assistant/sessions/' + encodeURIComponent(id) + '/fork', {
      method: 'POST', body: JSON.stringify(payload),
    }),
  reviewScope: (id: string) =>
    request<import('./types').ReviewScopeResponse>(
      '/api/assistant/sessions/' + encodeURIComponent(id) + '/review/scope',
    ),
  confirmReviewScope: (id: string, payload: Record<string, unknown> = {}) =>
    request<import('./types').ReviewScopeResponse & { session: SessionSummary }>(
      '/api/assistant/sessions/' + encodeURIComponent(id) + '/review/confirm',
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  recordReviewPackage: (id: string, payload: Record<string, unknown>) =>
    request<Record<string, any>>(
      '/api/assistant/sessions/' + encodeURIComponent(id) + '/review/package',
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  jevStatus: () => request<JevStatusResponse>('/api/jev/status'),
  jevTracks: () => request<JevTracksResponse>('/api/jev/tracks'),
  agents: () => request<AgentsResponse>('/api/agents'),
  agentApply: (agentId: string, dryRun = false) =>
    request<AgentActionResponse>('/api/agents/apply', {
      method: 'POST',
      body: JSON.stringify({ agent_id: agentId, dry_run: dryRun }),
    }),
  agentDisable: (agentId: string) =>
    request<AgentActionResponse>('/api/agents/disable', {
      method: 'POST',
      body: JSON.stringify({ agent_id: agentId }),
    }),
  agentRestore: (agentId: string) =>
    request<AgentActionResponse>('/api/agents/restore', {
      method: 'POST',
      body: JSON.stringify({ agent_id: agentId }),
    }),
  benchmarkLatest: () => request<BenchmarkLatestResponse>('/api/benchmark/latest'),

  // Connections are optional in the offline core. A 404 is intentionally left
  // as an error so the UI can distinguish "not installed" from "no accounts".
  connections: () => request<ConnectionsResponse>('/api/trader/connections'),
  connectionManifests: () => request<{ manifests: ConnectionManifest[] }>('/api/trader/connections/manifests'),
  connectionAccounts: () => request<{ accounts: ConnectionAccount[] }>('/api/trader/connections/accounts'),
  connectAccount: (providerId: string, payload: { credentials?: Record<string, string>; config?: Record<string, unknown> }) =>
    request<{ status: string; connection?: ConnectionStatus; scope?: ConnectionStatus['scope']; error?: string; safety: string }>(
      '/api/trader/connections/' + encodeURIComponent(providerId) + '/connect',
      { method: 'POST', body: JSON.stringify(payload) },
    ),
  syncAccount: (providerId: string) =>
    request<{ status: string; connection?: ConnectionStatus; imported_count?: number; updated_count?: number; partial?: boolean; errors?: string[]; safety: string }>(
      '/api/trader/connections/' + encodeURIComponent(providerId) + '/sync',
      { method: 'POST', body: JSON.stringify({}) },
    ),
  disconnectAccount: (providerId: string) =>
    request<{ status: string; connection?: ConnectionStatus; journal_preserved?: boolean; safety: string }>(
      '/api/trader/connections/' + encodeURIComponent(providerId) + '/disconnect',
      { method: 'POST', body: JSON.stringify({}) },
    ),
  snaptradeOAuthStart: (redirectUri: string) =>
    request<{ status: string; authorization_url: string; state: string; expires_in: number; safety: string }>(
      '/api/trader/connections/snaptrade-personal-mcp/oauth/start',
      { method: 'POST', body: JSON.stringify({ redirect_uri: redirectUri }) },
    ),
  preferences: () => request<{ preferences: Preferences; safety?: string }>('/api/preferences'),
  updatePreferences: (preferences: Partial<Preferences>) => request<{ preferences: Preferences; safety?: string }>('/api/preferences', { method: 'POST', body: JSON.stringify(preferences) }),

  cancelTurn: (id: string) =>
    request<{ status: string; session: SessionSummary }>(
      '/api/assistant/sessions/' + encodeURIComponent(id) + '/cancel',
      { method: 'POST', body: JSON.stringify({}) },
    ),
  resumeTurn: (id: string, text = '', handlers?: StreamHandlers) =>
    handlers
      ? streamResume(id, text, handlers)
      : Promise.reject(new Error('resume handlers are required')),
};

function clean(params: Record<string, unknown>): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') out[key] = String(value);
  }
  return out;
}

export type BacktestEnvelope = BacktestRunDetail | {
  status?: string;
  run_id?: string;
  data?: Record<string, unknown>;
  result?: Record<string, unknown>;
  run?: Record<string, unknown>;
  safety?: string;
};

export type ReplayEnvelope = ReplaySession | { status?: string; session?: Record<string, unknown>; frame?: Record<string, unknown> | null; safety?: string };

function normalizeBacktest(raw: BacktestEnvelope): BacktestRunDetail {
  const envelope = raw as Record<string, unknown>;
  const source = (envelope.result || envelope.run || raw) as Record<string, unknown>;
  const data = (envelope.data || {}) as Record<string, unknown>;
  return {
    ...(source as unknown as BacktestRunDetail),
    run_id: String(source.run_id || envelope.run_id || ''),
    symbol: String(source.symbol || data.symbol || ''),
    interval: String(source.interval || data.interval || ''),
    strategy_name: String(source.strategy_name || ''),
    started_at: String(source.started_at || ''),
    spec: (source.spec || {}) as Record<string, unknown>,
    metrics: (source.metrics || {}) as Record<string, number | string | null>,
    equity_curve: Array.isArray(source.equity_curve) ? source.equity_curve as BacktestRunDetail['equity_curve'] : [],
    trades: Array.isArray(source.trades) ? source.trades as BacktestRunDetail['trades'] : [],
    bar_count: Number(source.bar_count || data.bar_count || 0) || undefined,
    initial_cash: Number(source.initial_cash || 0) || undefined,
    final_equity: Number(source.final_equity || 0) || undefined,
    safety: String(envelope.safety || source.safety || 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE'),
    historical_summary: !('trades' in source) && Boolean(envelope.run),
  };
}

function normalizeReplay(raw: ReplayEnvelope): ReplaySession {
  const envelope = raw as Record<string, unknown>;
  const source = (envelope.session || raw) as Record<string, unknown>;
  const bars = Array.isArray(source.bars) ? source.bars : [];
  const providerId = String(source.provider_id || source.provider || '');
  return {
    ...(source as unknown as ReplaySession),
    session_id: String(source.session_id || ''),
    mode: source.mode === 'training' ? 'training' : 'review',
    symbol: String(source.symbol || ''),
    interval: String(source.interval || ''),
    provider: providerId,
    provider_id: providerId,
    source: String(source.source || ''),
    cursor: Number(source.cursor ?? source.index ?? 0),
    bar_count: Number(source.bar_count ?? source.frame_count ?? bars.length),
    bars: bars as ReplaySession['bars'],
    markers: Array.isArray(source.markers) ? source.markers as ReplaySession['markers'] : [],
    warnings: Array.isArray(source.warnings) ? source.warnings as string[] : [],
    created_at: String(source.created_at || ''),
    safety: String(envelope.safety || source.safety || 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE'),
  };
}

function normalizeMistakes(raw: unknown): MistakeResponse {
  const envelope = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const rows = Array.isArray(envelope.rows) ? envelope.rows : Array.isArray(envelope.clusters) ? envelope.clusters : [];
  return {
    ...(envelope as unknown as MistakeResponse),
    status: String(envelope.status || 'ok'),
    count: rows.length,
    rows: rows as MistakeResponse['rows'],
    safety: String(envelope.safety || 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE'),
  };
}

function normalizeEdges(raw: unknown): EdgeResponse {
  const envelope = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const rows = Array.isArray(envelope.rows) ? envelope.rows : Array.isArray(envelope.edges) ? envelope.edges : [];
  return {
    ...(envelope as unknown as EdgeResponse),
    status: String(envelope.status || 'ok'),
    count: rows.length,
    rows: rows as EdgeResponse['rows'],
    safety: String(envelope.safety || 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE'),
  };
}

function normalizePlaybooks(raw: unknown): Playbooks {
  const envelope = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const list = Array.isArray(envelope.playbooks) ? envelope.playbooks : [];
  const stats = (envelope.stats && typeof envelope.stats === 'object' ? envelope.stats : {}) as Record<string, unknown>;
  return {
    ...(envelope as unknown as Playbooks),
    playbooks: list.map((item) => {
      const row = (item && typeof item === 'object' ? item : {}) as Record<string, unknown>;
      const rules = Array.isArray(row.rules) ? row.rules.map(String) : [];
      const tags = Array.isArray(row.tags) ? row.tags.map(String) : [];
      return {
        ...(row as unknown as Playbook),
        playbook_id: String(row.playbook_id || ''),
        name: String(row.name || row.key || row.playbook_id || ''),
        description: String(row.description || ''),
        setup: String(row.setup || row.dimension || ''),
        entry_rules: Array.isArray(row.entry_rules) ? row.entry_rules.map(String) : rules,
        exit_rules: Array.isArray(row.exit_rules) ? row.exit_rules.map(String) : [],
        risk_rules: Array.isArray(row.risk_rules) ? row.risk_rules.map(String) : [],
        tags,
        created_at: String(row.created_at || ''),
        updated_at: String(row.updated_at || ''),
      };
    }),
    stats: stats as Playbooks['stats'],
    safety: String(envelope.safety || 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE'),
  };
}

function normalizeBreakdown(raw: unknown, dimension: string): TraderBreakdown {
  const envelope = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const grouped = (envelope.breakdown && typeof envelope.breakdown === 'object' ? envelope.breakdown : {}) as Record<string, unknown>;
  const rows = Array.isArray(envelope.rows) ? envelope.rows : Array.isArray(grouped[dimension]) ? grouped[dimension] : [];
  return {
    ...(envelope as unknown as TraderBreakdown),
    dimension: String(envelope.dimension || dimension),
    rows: rows as TraderBreakdown['rows'],
    safety: String(envelope.safety || 'READ_ONLY_NO_ORDER_NO_CANCEL_NO_TRADE'),
  };
}

export interface StreamHandlers {
  onEvent: (event: Record<string, any>) => void;
  onError: (message: string) => void;
  onDone: () => void;
  signal?: AbortSignal;
}

// The assistant turn is a server-sent event stream. The same events are stored
// locally, so a dropped stream can be recovered by reloading the session.
export async function streamTurn(sessionId: string, text: string, handlers: StreamHandlers): Promise<void> {
  const response = await fetch(apiUrl('/api/assistant/sessions/' + encodeURIComponent(sessionId) + '/messages'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
    signal: handlers.signal,
  });
  if (!response.ok || !response.body) {
    const detail = await response.text().catch(() => '');
    handlers.onError(detail || 'stream failed: ' + response.status);
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split('\n\n');
    buffer = frames.pop() || '';
    for (const frame of frames) {
      const line = frame.split('\n').find((item) => item.startsWith('data:'));
      if (!line) continue;
      try {
        handlers.onEvent(JSON.parse(line.slice(5).trim()));
      } catch {
        // A partial frame is not worth failing the whole turn over.
      }
    }
  }
  handlers.onDone();
}

export async function streamResume(sessionId: string, text: string, handlers: StreamHandlers): Promise<void> {
  const response = await fetch(apiUrl('/api/assistant/sessions/' + encodeURIComponent(sessionId) + '/resume'), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
    signal: handlers.signal,
  });
  if (!response.ok || !response.body) {
    const detail = await response.text().catch(() => '');
    handlers.onError(detail || 'resume failed: ' + response.status);
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split('\n\n');
    buffer = frames.pop() || '';
    for (const frame of frames) {
      const line = frame.split('\n').find((item) => item.startsWith('data:'));
      if (!line) continue;
      try { handlers.onEvent(JSON.parse(line.slice(5).trim())); } catch { /* ignore partial frame */ }
    }
  }
  handlers.onDone();
}

export function readFileAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || '');
      resolve(result.slice(result.indexOf(',') + 1));
    };
    reader.onerror = () => reject(new Error('could not read the selected file'));
    reader.readAsDataURL(file);
  });
}

export type { Extraction };

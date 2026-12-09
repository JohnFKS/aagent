// 统一的 API 请求封装:
// - 所有请求 120 秒超时(AbortController);
// - 非 2xx 响应统一转成中文 ApiError(detail/reason 优先,兼容 FastAPI 校验错误数组);
// - 网络不通 / 超时给出中文场景文案,由各面板以错误条 + toast 展示。

// 默认请求超时 120s;LLM/回测等长任务在各端点单独放宽。
const DEFAULT_TIMEOUT = 120000;

// 局域网访问令牌:从 URL ?token=xxx 取一次,存 sessionStorage(仅当前标签页会话)。
// 立刻从地址栏移除,避免令牌留在历史记录/截图中;API 请求统一带 X-Mcp-Token 头。
const TOKEN_KEY = 'aquant.mcp.token';
function adoptTokenFromUrl() {
  try {
    const url = new URL(window.location.href);
    const token = url.searchParams.get('token');
    if (token === null) return;
    if (token.trim()) window.sessionStorage.setItem(TOKEN_KEY, token.trim());
    else window.sessionStorage.removeItem(TOKEN_KEY);
    url.searchParams.delete('token');
    window.history.replaceState(null, '', `${url.pathname}${url.search}${url.hash}`);
  } catch {
    // 隐私模式等场景不可用 sessionStorage:直接忽略,请求退回无令牌(后端会 401)
  }
}
adoptTokenFromUrl();
export function apiToken() {
  try { return window.sessionStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; }
}

/** 携带 HTTP 状态码与后端原始 JSON 的错误对象,便于调用方处理 422 的 verdict 等数据。 */
export class ApiError extends Error {
  constructor(message, status, data) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.data = data;
  }
}

// 把 fetch 抛出的原生异常(AbortError / TypeError)翻译成中文文案
function normalizeNativeError(err) {
  if (err && err.name === 'AbortError') {
    return new ApiError(
      '请求超时:后端可能仍在计算(真实 LLM 对话 / 多策略竞技场可能需要数分钟),请稍后重试。',
      0,
      null,
    );
  }
  // fetch 连接失败通常是 TypeError: Failed to fetch
  return new ApiError(
    '无法连接后端服务:请确认 FastAPI 已启动(默认 http://localhost:8000),且开发代理已配置 /api。',
    0,
    null,
  );
}

// 从后端错误 body 里提取可读信息:优先 detail / reason;数组按 FastAPI 校验错误格式展开
function extractDetail(data) {
  if (!data) return '';
  const d = data.detail ?? data.reason;
  if (typeof d === 'string' && d) return d;
  if (Array.isArray(d)) {
    return d
      .map((it) => `${(it.loc || []).join('.')}: ${it.msg}`)
      .join('; ');
  }
  if (d) return JSON.stringify(d);
  return '';
}

// 生成回测进度追踪 id(前端发起回测时统一携带,用于实时查进度/日志)
export function newProgressId() {
  return `pg_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
}

// 底层请求:返回解析后的 JSON;任何失败都抛 ApiError(中文消息)
async function request(path, { method = 'GET', body, timeout = DEFAULT_TIMEOUT, progressId } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  const headers = {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (progressId) headers['X-Progress-Id'] = progressId;
  const token = apiToken();
  if (token) headers['X-Mcp-Token'] = token;
  let res;
  let raw = '';
  try {
    res = await fetch(path, {
      method,
      headers: Object.keys(headers).length ? headers : undefined,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    });
    // 先读文本再 JSON.parse,读体阶段的中断也能被统一捕获
    raw = await res.text();
  } catch (err) {
    throw normalizeNativeError(err);
  } finally {
    clearTimeout(timer);
  }

  // JSON 解析容错:后端异常时可能返回纯文本
  let data = null;
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch {
      data = null;
    }
  }

  if (!res.ok) {
    const extra = extractDetail(data);
    let msg;
    if (extra) {
      msg = `后端返回 HTTP ${res.status}:${extra}`;
    } else if (res.status >= 500) {
      // 无 JSON body 的 5xx:多为服务未启动 / 代理不可达(vite 代理转发失败)
      msg = `后端服务异常(HTTP ${res.status}):请确认 FastAPI 已启动且 /api 代理指向正确端口。`;
    } else {
      msg = `后端返回 HTTP ${res.status},接口异常。`;
    }
    throw new ApiError(msg, res.status, data);
  }
  return data;
}

// 平台四个端点(契约见 docs/design.md 第 3 节)
export const api = {
  // GET /api/health → {"status":"ok","version"}(健康检查用短超时,快速判定后端在线)
  health: () => request('/api/health', { method: 'GET', timeout: 8000 }),
  // POST /api/chat {text,start,end} → 编排管线结果(steps/code/verdict/metrics/report)
  // 真实 LLM 单次 120s + 最多 2 次重试与退避,最坏约 366s,留缓冲到 7 分钟
  chat: (payload, progressId) => request('/api/chat', { method: 'POST', body: payload, timeout: 420000, progressId }),
  // POST /api/validate {code,start?,end?} → Layer 1 校验结论 + 中文摘要
  validate: (payload) => request('/api/validate', { method: 'POST', body: payload }),
  // 回测相关端点第二参数可传 progressId(newProgressId() 生成),后端据此实时记录进度/日志
  // POST /api/backtest {code,start,end,cash?,benchmark?,overrides?} →
  // 200 指标+收益图序列 / 422 拦截(verdict)。区间超出 bundle 时后端会自动
  // 拉取最新行情重建数据(首次触发约 30~90s),超时放宽到 300s。
  backtest: (payload, progressId) => request('/api/backtest', { method: 'POST', body: payload, timeout: 300000, progressId }),
  // POST /api/verify {code,start,end,is_ratio?,cash?,benchmark?,overrides?} →
  // 分层验证(Layer 4,样本内/样本外对照 + checks + 随机基准 + 模拟盘清单)。
  // 内部要跑两次回测(约 5~20 秒),超时放宽到 300s。
  verify: (payload, progressId) => request('/api/verify', { method: 'POST', body: payload, timeout: 300000, progressId }),
  // POST /api/verify/walkforward → Layer 4 扩展:滚动窗口稳定性(一次回测 + 连续测试窗的
  // 策略/基准超额与判定)。请求体同 /api/verify(不含 is_ratio),另有 train_days / test_days。
  verifyWalkforward: (payload, progressId) => request('/api/verify/walkforward', { method: 'POST', body: payload, timeout: 300000, progressId }),
  // POST /api/verify/regimes → Layer 4 扩展:市场状态分段压力测试(上行/震荡/下行各自表现)。
  verifyRegimes: (payload, progressId) => request('/api/verify/regimes', { method: 'POST', body: payload, timeout: 300000, progressId }),
  // POST /api/arena {candidates(1~6),start,end,cash?} → 多策略竞技场排名
  // (候选数 × 回测耗时,真实 bundle 回测较慢,超时放宽到 600s)
  arena: (payload, progressId) => request('/api/arena', { method: 'POST', body: payload, timeout: 600000, progressId }),
  // POST /api/optimize {code,start,end,rounds?(1~5,默认2),cash?,overrides?} →
  // AI 自动优化:先跑基线回测,再循环"LLM 分析 → 改写 → 回测对照"N 轮,返回最优版本与演进史。
  // 每轮 ≈ 1 次 LLM 生成(30~120s)+ 2 次回测;rounds=2 常见 2~5 分钟 → 超时放宽到 900s。
  optimize: (payload, progressId) => request('/api/optimize', { method: 'POST', body: payload, timeout: 900000, progressId }),
  // 投研决策与自进化(纯计算,无回测;默认 120s 足够)
  strategyFromConfig: (payload) => request('/api/strategy/from-config', { method: 'POST', body: payload }),
  investmentDecide: (payload) => request('/api/investment/decide', { method: 'POST', body: payload }),
  evolutionIterate: (payload) => request('/api/evolution/iterate', { method: 'POST', body: payload }),
  evolutionDistill: (payload) => request('/api/evolution/distill', { method: 'POST', body: payload }),
  knowledgeSearch: (params = {}) => {
    const qs = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => { if (v) qs.set(k, String(v)); });
    return request(`/api/knowledge/search?${qs.toString()}`, { method: 'GET' });
  },
  // GET /api/kline?oid=&start=&end= → K 线行情(真实价日线,最多 500 根,超出后端抽样)
  // GET + query 参数;oid 必填,start/end('YYYY-MM-DD')可选,缺省 120s 超时
  kline: ({ oid, start, end } = {}) => {
    const qs = new URLSearchParams({ oid: String(oid ?? '') });
    if (start) qs.set('start', start);
    if (end) qs.set('end', end);
    return request(`/api/kline?${qs.toString()}`, { method: 'GET', timeout: DEFAULT_TIMEOUT });
  },

  // ---- 多轮对话会话:策略全程可见/可编辑/可回退/可对比 ----
  sessions: () => request('/api/sessions', { method: 'GET' }),
  sessionCreate: (payload) => request('/api/sessions', { method: 'POST', body: payload }),
  sessionGet: (sid) => request(`/api/sessions/${encodeURIComponent(sid)}`, { method: 'GET' }),
  sessionUpdate: (sid, payload) => request(`/api/sessions/${encodeURIComponent(sid)}`, { method: 'PATCH', body: payload }),
  sessionDelete: (sid, permanent = false) => request(
    `/api/sessions/${encodeURIComponent(sid)}${permanent ? '?permanent=true' : ''}`,
    { method: 'DELETE' },
  ),
  // 每轮 = LLM 改码 + 回测,超时放宽到 900s(与 MCP 侧一致)
  sessionTurn: (sid, payload, progressId) => request(`/api/sessions/${encodeURIComponent(sid)}/turns`, {
    method: 'POST', body: payload, timeout: 900000, progressId,
  }),
  sessionEditCode: (sid, payload, progressId) => request(`/api/sessions/${encodeURIComponent(sid)}/code`, {
    method: 'PUT', body: payload, timeout: 300000, progressId,
  }),
  sessionBacktest: (sid, progressId) => request(`/api/sessions/${encodeURIComponent(sid)}/backtest`, {
    method: 'POST', timeout: 300000, progressId,
  }),
  sessionRollback: (sid, payload) => request(`/api/sessions/${encodeURIComponent(sid)}/rollback`, {
    method: 'POST', body: payload,
  }),
  sessionVersions: (sid) => request(`/api/sessions/${encodeURIComponent(sid)}/versions`, { method: 'GET' }),
  sessionVersion: (sid, vid) => request(`/api/sessions/${encodeURIComponent(sid)}/versions/${encodeURIComponent(vid)}`, { method: 'GET' }),
  sessionDiff: (sid, from, to) => {
    const qs = new URLSearchParams({ from_version: String(from ?? '') });
    if (to) qs.set('to_version', String(to));
    return request(`/api/sessions/${encodeURIComponent(sid)}/diff?${qs.toString()}`, { method: 'GET' });
  },

  // ---- 历史对话与策略版本的增删改查 ----
  sessionTurns: (sid) => request(`/api/sessions/${encodeURIComponent(sid)}/turns`, { method: 'GET' }),
  sessionTurnAdd: (sid, payload) => request(`/api/sessions/${encodeURIComponent(sid)}/turns/message`, {
    method: 'POST', body: payload,
  }),
  sessionTurnUpdate: (sid, tid, payload) => request(
    `/api/sessions/${encodeURIComponent(sid)}/turns/${encodeURIComponent(tid)}`,
    { method: 'PATCH', body: payload },
  ),
  sessionTurnDelete: (sid, tid) => request(
    `/api/sessions/${encodeURIComponent(sid)}/turns/${encodeURIComponent(tid)}`,
    { method: 'DELETE' },
  ),
  sessionVersionUpdate: (sid, vid, payload) => request(
    `/api/sessions/${encodeURIComponent(sid)}/versions/${encodeURIComponent(vid)}`,
    { method: 'PATCH', body: payload },
  ),
  sessionVersionDelete: (sid, vid) => request(
    `/api/sessions/${encodeURIComponent(sid)}/versions/${encodeURIComponent(vid)}`,
    { method: 'DELETE' },
  ),

  // ---- 本地数据管理(数据池盘点/预下载/删除/缓存清理) ----
  // 预下载/删除为重建型操作(约 30~90s),超时放宽到 300s。
  dataOverview: () => request('/api/data/overview', { method: 'GET' }),
  healthData: () => request('/api/health/data', { method: 'GET' }),
  dataFetch: (payload) => request('/api/data/fetch', { method: 'POST', body: payload, timeout: 300000 }),
  dataRemoveInstruments: (payload) => request('/api/data/instruments/remove', { method: 'POST', body: payload, timeout: 300000 }),
  dataCacheClear: () => request('/api/data/cache/clear', { method: 'POST', timeout: 60000 }),
  // 数据纪律:回测前质检报告 + 冻结快照(只读校验、创建为写操作)
  dataQuality: (maxInstruments) => request(
    `/api/data/quality${maxInstruments ? `?max_instruments=${maxInstruments}` : ''}`,
    { method: 'GET' },
  ),
  dataSnapshots: () => request('/api/data/snapshots', { method: 'GET' }),
  dataSnapshotCreate: (payload) => request('/api/data/snapshots', { method: 'POST', body: payload, timeout: 120000 }),
  dataSnapshotDetail: (name) => request(`/api/data/snapshots/${encodeURIComponent(name)}`, { method: 'GET' }),

  // ---- 大模型 API 设置 ----
  llmSettings: () => request('/api/settings/llm', { method: 'GET' }),
  saveLlmSettings: (payload) => request('/api/settings/llm', { method: 'PUT', body: payload }),
  testLlmSettings: (payload) => request('/api/settings/llm/test', { method: 'POST', body: payload, timeout: 180000 }),
  resetLlmSettings: () => request('/api/settings/llm', { method: 'DELETE' }),

  // ---- 数据源凭据(Tushare Token / FRED API Key,接口只回脱敏值) ----
  dataCredentials: () => request('/api/settings/data-credentials', { method: 'GET' }),
  saveDataCredentials: (payload) => request('/api/settings/data-credentials', { method: 'PUT', body: payload }),
  resetDataCredentials: () => request('/api/settings/data-credentials', { method: 'DELETE' }),

  // ---- 实时进度与日志:任意回测请求带 X-Progress-Id 后,用此端点增量拉取 ----
  // since = 上次拿到的最大 event seq,仅返回更新的事件(轮询友好)
  progress: (pid, since = 0) => request(`/api/progress/${encodeURIComponent(pid)}?since=${since}`, { method: 'GET' }),

  // ---- 后台回测与回测记录(提交即返回 job_id,结果异步查询)----
  submitBacktestJob: (payload, progressId) => request('/api/backtests', { method: 'POST', body: payload, progressId }),
  backtestJobs: (status) => request(
    `/api/backtests${status ? `?status=${encodeURIComponent(status)}` : ''}`,
    { method: 'GET' },
  ),
  getBacktestJob: (jid) => request(`/api/backtests/${encodeURIComponent(jid)}`, { method: 'GET' }),
  cancelBacktestJob: (jid) => request(`/api/backtests/${encodeURIComponent(jid)}/cancel`, { method: 'POST' }),
};

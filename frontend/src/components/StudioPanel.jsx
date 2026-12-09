// 策略工坊(StudioPanel):手动模式 —— 用户自己编辑策略代码、自行选择回测与分析,
// 全程不依赖 LLM。对应需求:"项目并不是全 agent 的,用户也可以自己编辑策略代码
// 然后自行选择如何回测如何分析"。
// - 代码编辑器(CodeEditor,自实现行号 + Tab 缩进) + 三套起步模板(可过校验、可成交);
//   接收对话栏"送入策略工坊编辑"的跨 Tab seed(studioSeed 自增触发填充,seed 优先于草稿);
// - 本地策略库:localStorage `aquant_studio_strategies`([{name, code, ts}]),
//   保存(命名)/载入/删除/导出 .py;编辑草稿自动存 `aquant_studio_draft`,刷新恢复;
// - 回测设置:起止日期 + 初始资金;高级折叠区(保守参数覆盖 → overrides,
//   留空 = 平台默认,激进值由后端 422 拦截并展示 findings);
// - AI 自动优化区(OptimizePanel → POST /api/optimize):对当前编辑器代码一键发起
//   "根据回测结果自动调整超参数/代码/逻辑"的优化,展示演进史并可一键采用最优版本;
// - 分析方式自选(至少一项):基础回测(必选)/ 分层验证(/api/verify)/ K 线行情;
// - 提交按勾选项顺序执行,loading 分步展示;422 拦截条 + findings、400 bundle 指引、
//   超时友好提示。顶部说明条强调:所有回测仍经四层校验(保守参数强制)。
import { useEffect, useMemo, useRef, useState } from 'react';
import { api, newProgressId } from '../api.js';
import ProgressPanel from './ProgressPanel.jsx';
import { STUDIO_TEMPLATES, DEFAULT_START, DEFAULT_END } from '../samples.js';
import CodeEditor from './CodeEditor.jsx';
import MetricsCards from './MetricsCards.jsx';
import DataProvenance from './DataProvenance.jsx';
import KlineChart from './KlineChart.jsx';
import NetValueChart from './NetValueChart.jsx';
import MonthlyReturnsTable from './MonthlyReturnsTable.jsx';
import AttributionPanel from './AttributionPanel.jsx';
import TrackingPanel from './TrackingPanel.jsx';
import RunLogPanel from './RunLogPanel.jsx';
import TradesTable from './TradesTable.jsx';
import DailyHoldingsPanel from './DailyHoldingsPanel.jsx';
import FindingsList from './FindingsList.jsx';
import CodeBlock from './CodeBlock.jsx';
import VerifyResult from './VerifyResult.jsx';
import RobustnessResult from './RobustnessResult.jsx';

// Layer 4 扩展分析项:kind 与后端响应的 kind 一致;phase 为执行阶段名(用于进度与按钮文案)
const ROBUST_ITEMS = [
  { kind: 'walk_forward', label: '滚动稳定性', phase: 'walkforward', title: '滚动稳定性分析' },
  { kind: 'regime', label: '市场状态分段', phase: 'regimes', title: '市场状态分段' },
];
import OptimizePanel from './OptimizePanel.jsx';
import { STOCK_POOL } from '../guideContent.js';

// localStorage 键:本地策略库(数组)/ 编辑草稿(纯文本)
const LS_LIBRARY = 'aquant_studio_strategies';
const LS_DRAFT = 'aquant_studio_draft';

// 默认初始资金:100 万
const DEFAULT_CASH = '1000000';

// A 股基准:自由输入(datalist 组合框)—— 指数快捷项 + 标的池全部合约 + 不设基准。
// 后端 /api/backtest 对任意 bundle 内合约均支持作为基准(指数/个股/ETF 均可);
// 'none' = 不设基准;空 = 平台默认(上证指数)。非法 oid 由前端预检拦截。
const BENCHMARK_PRESETS = [
  { value: '000001.XSHG', label: '上证指数(默认)' },
  { value: '000300.XSHG', label: '沪深300' },
  { value: 'none', label: '不设基准' },
];

// 基准输入归一化:'000001.XSHE' 等 oid / 'none' / 空 → 合法值;非法返回 undefined
function normalizeBenchmark(raw) {
  const v = String(raw ?? '').trim().toUpperCase();
  if (!v) return undefined; // 留空 = 用平台默认
  if (v === 'NONE' || v === '无' || v === '不设基准') return 'none';
  if (/^\d{6}\.(XSHE|XSHG|BJ)$/.test(v)) return v;
  return undefined;
}

// A 股 order_book_id 形态(与 ChatPanel 同口径):
// 宽松版用于从代码提取,严格版用于校验手动输入
const OID_EXTRACT_RE = /\b\d{6}\.(?:XSHE|XSHG|BJ)\b/;
const OID_STRICT_RE = /^\d{6}\.(XSHE|XSHG|BJ)$/;

// 从策略代码正则提取第一个 order_book_id(如 context.s1 = "000001.XSHE");无则 ''
function extractOid(code) {
  const m = OID_EXTRACT_RE.exec(String(code || '').toUpperCase());
  return m ? m[0] : '';
}

// 读取本地策略库(损坏/越权形态一律按空库处理,不崩)
function loadLibrary() {
  try {
    const arr = JSON.parse(localStorage.getItem(LS_LIBRARY) || '[]');
    if (!Array.isArray(arr)) return [];
    return arr.filter(
      (it) => it && typeof it.name === 'string' && typeof it.code === 'string',
    );
  } catch {
    return [];
  }
}

function persistLibrary(list) {
  try {
    localStorage.setItem(LS_LIBRARY, JSON.stringify(list));
    return true;
  } catch {
    return false; // 隐私模式 / 配额溢出:静默失败,界面仍可用
  }
}

// 导出文件名:替换文件系统非法字符,限长
function sanitizeFilename(name) {
  const base = String(name || 'strategy').replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 50);
  return base || 'strategy';
}

// 时间戳 → 本地可读时间
function fmtTs(ts) {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return '—';
  try {
    return new Date(n).toLocaleString('zh-CN', { hour12: false });
  } catch {
    return '—';
  }
}

export default function StudioPanel({ notify, studioSeed, onJobsSubmitted }) {
  // ---- 编辑器与草稿 ----
  // 首次进入:恢复上次编辑草稿;无草稿时载入默认模板(双均线,最直观)
  const [code, setCode] = useState(() => {
    try {
      const draft = localStorage.getItem(LS_DRAFT);
      if (typeof draft === 'string' && draft.trim()) return draft;
    } catch {
      /* localStorage 不可用:直接用默认模板 */
    }
    return STUDIO_TEMPLATES[0].code;
  });
  const [templateKey, setTemplateKey] = useState(''); // 模板下拉是"动作",选完即复位占位项

  // 草稿自动保存(400ms 防抖,避免每个键击都写 localStorage)
  useEffect(() => {
    const timer = setTimeout(() => {
      try {
        localStorage.setItem(LS_DRAFT, code);
      } catch {
        /* 忽略写入失败(隐私模式/配额) */
      }
    }, 400);
    return () => clearTimeout(timer);
  }, [code]);

  // 接收对话栏"送入策略工坊编辑"(App.jsx 跨 Tab seed):seed 到达时填入编辑器。
  // seed 优先于草稿;覆盖非空且不同的内容前先确认,与模板/本地策略载入同口径。
  useEffect(() => {
    const s = studioSeed;
    if (!s || !s.n || !s.code) return;
    if (code.trim() && code !== s.code && !window.confirm('送入的生成代码将覆盖当前编辑器内容,是否继续?')) {
      return;
    }
    setCode(s.code);
    notify('success', '已把对话生成的代码填入策略工坊编辑器(草稿已同步)。');
  }, [studioSeed?.n]); // eslint-disable-line react-hooks/exhaustive-deps

  // ---- 本地策略库 ----
  const [library, setLibrary] = useState(loadLibrary);
  const [saveName, setSaveName] = useState('');

  // ---- 回测设置 ----
  const [start, setStart] = useState(DEFAULT_START);
  const [end, setEnd] = useState(DEFAULT_END);
  const [cash, setCash] = useState(DEFAULT_CASH);
  const [benchmark, setBenchmark] = useState('000001.XSHG'); // A股基准(自由输入,空=默认)
  const [advOpen, setAdvOpen] = useState(false); // 高级(保守参数)折叠区
  const [slippage, setSlippage] = useState(''); // 留空 = 平台默认 0.002
  const [volumePercent, setVolumePercent] = useState(''); // 留空 = 平台默认

  // ---- 分析方式(基础回测必选,其余自选)----
  const [doVerify, setDoVerify] = useState(false);
  const [doKline, setDoKline] = useState(false);
  // Layer 4 扩展:滚动窗口稳定性 / 市场状态分段(各一次回测)
  const [doWalkforward, setDoWalkforward] = useState(false);
  const [doRegimes, setDoRegimes] = useState(false);

  // ---- 执行状态 ----
  const [phase, setPhase] = useState(''); // '' | 'basic' | 'verify' | 'walkforward' | 'regimes' | 'kline'
  const [error, setError] = useState(''); // 网络 / HTTP 层错误条
  // 基础回测后台任务:job_id 用于「终止回测」;轮询期间由 ref 承载最新 id(规避闭包陈旧)
  const [activeJobId, setActiveJobId] = useState('');
  const [cancelling, setCancelling] = useState(false);
  const activeJobRef = useRef('');
  // 实时进度追踪 id:基础回测/后台回测提交时生成,传给 ProgressPanel 轮询
  const [progressId, setProgressId] = useState('');
  const [progressActive, setProgressActive] = useState(false);
  // AI 优化进行中(OptimizePanel 反向通知):与主分析双向互斥,避免两个长任务并发
  const [optBusy, setOptBusy] = useState(false);

  // ---- 结果 ----
  const [btRes, setBtRes] = useState(null); // {kind:'ok'|'rejected'|'error', ...}
  const [verifyFail, setVerifyFail] = useState(null); // {kind:'rejected'|'error', detail, verdict?}
  const [verifyRes, setVerifyRes] = useState(null); // /api/verify 200 响应
  // Layer 4 扩展结果:{walk_forward?: {res?|fail?}, regime?: {res?|fail?}}
  const [robust, setRobust] = useState({});

  // ---- K 线(勾选后执行;标的优先从代码提取,提取不到给输入框)----
  const [klineOid, setKlineOid] = useState('');
  const [klineDraft, setKlineDraft] = useState('');
  const [klineCandles, setKlineCandles] = useState(null);
  const [klineLoading, setKlineLoading] = useState(false);
  const [klineError, setKlineError] = useState('');

  const running = phase !== '';
  // 任一长任务(主分析 / AI 优化)进行中即视为忙碌
  const busy = running || optBusy;
  // 代码中可自动识别的标的(每次渲染实时计算,用于决定是否显示手动输入框)
  const autoOid = useMemo(() => extractOid(code), [code]);

  // ---- 模板 ----
  function applyTemplate(key) {
    const tpl = STUDIO_TEMPLATES.find((t) => t.key === key);
    if (!tpl) return;
    // 覆盖非空且不同的自定义代码前先确认,防误丢手写内容
    if (code.trim() && code !== tpl.code && !window.confirm(`载入模板"${tpl.name}"会覆盖当前编辑内容,是否继续?`)) {
      return;
    }
    setCode(tpl.code);
    notify('info', `已载入模板:${tpl.name}(草稿已同步)。`);
  }

  function onTemplateSelect(e) {
    const key = e.target.value;
    setTemplateKey(''); // 下拉复位到占位项(纯动作语义)
    if (key) applyTemplate(key);
  }

  // ---- 本地策略库:保存 / 载入 / 删除 / 导出 ----
  function saveStrategy() {
    const name = saveName.trim();
    if (!name) {
      setError('保存前请先填写策略名。');
      return;
    }
    if (!code.trim()) {
      setError('当前编辑器为空,没有可保存的代码。');
      return;
    }
    const item = { name, code, ts: Date.now() };
    const next = [...library.filter((it) => it.name !== name), item]; // 同名覆盖(更新)
    if (persistLibrary(next)) {
      setLibrary(next);
      notify('success', `已保存策略"${name}"到本地策略库。`);
    } else {
      setError('保存失败:浏览器 localStorage 不可用(隐私模式或配额已满)。');
    }
  }

  function loadStrategy(item) {
    if (code.trim() && code !== item.code && !window.confirm(`载入"${item.name}"会覆盖当前编辑内容,是否继续?`)) {
      return;
    }
    setCode(item.code);
    setSaveName(item.name);
    setError('');
    notify('info', `已载入本地策略:${item.name}。`);
  }

  function deleteStrategy(name) {
    const next = library.filter((it) => it.name !== name);
    if (persistLibrary(next)) {
      setLibrary(next);
      notify('info', `已删除本地策略:${name}。`);
    } else {
      setError('删除失败:浏览器 localStorage 不可用。');
    }
  }

  // 导出 .py:Blob + 隐藏 <a download>(无需后端)
  function exportStrategy(item) {
    try {
      const blob = new Blob([item.code], { type: 'text/x-python;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${sanitizeFilename(item.name)}.py`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch {
      notify('error', '导出失败:浏览器下载能力不可用。');
    }
  }

  // ---- 高级参数 → overrides(只随填写项发送;激进值由后端 422 拦截)----
  function buildOverrides() {
    const sim = {};
    if (slippage.trim() !== '') sim.slippage = Number(slippage);
    if (volumePercent.trim() !== '') sim.volume_percent = Number(volumePercent);
    return Object.keys(sim).length > 0 ? { sys_simulation: sim } : null;
  }

  // ---- 输入预检 → 回测 payload(同步分析 / 后台回测共用;格式错误就地拦截)----
  function buildPayload() {
    if (!code.trim()) {
      setError('请先编写或载入策略代码(可从模板下拉起步)。');
      return null;
    }
    if (!start || !end) {
      setError('请选择回测起始与结束日期。');
      return null;
    }
    if (start > end) {
      setError('起始日期不能晚于结束日期。');
      return null;
    }
    const cashNum = Number(cash);
    if (!Number.isFinite(cashNum) || cashNum <= 0) {
      setError('初始资金应为正数(默认 1000000)。');
      return null;
    }
    if (slippage.trim() !== '' && !Number.isFinite(Number(slippage))) {
      setError('滑点应为数字(如 0.003);留空使用平台默认 0.002。');
      return null;
    }
    if (volumePercent.trim() !== '' && !Number.isFinite(Number(volumePercent))) {
      setError('成交量占比应为数字(如 0.1);留空使用平台默认。');
      return null;
    }
    const benchmarkNorm = normalizeBenchmark(benchmark);
    if (benchmark.trim() !== '' && benchmarkNorm === undefined) {
      setError('基准代码格式应为 6 位数字 + 交易所后缀(如 000300.XSHG),或填 none 表示不设基准;留空用平台默认上证指数。');
      return null;
    }
    const overrides = buildOverrides();
    const payload = { code, start, end, cash: cashNum };
    if (benchmarkNorm !== undefined) payload.benchmark = benchmarkNorm;
    if (overrides) payload.overrides = overrides;
    return payload;
  }

  // ---- 后台回测:提交即返回,不阻塞页面;进度/结果到「回测记录」查看 ----
  async function submitBackground() {
    if (busy) return;
    const payload = buildPayload();
    if (!payload) return;
    setError('');
    const pid = newProgressId();
    setProgressId(pid);
    setProgressActive(true);
    try {
      const data = await api.submitBacktestJob(payload, pid);
      notify('success', `后台回测已提交(job_id: ${data?.job_id || '—'}),下方实时进度与「回测记录」均可查看。`);
      if (typeof onJobsSubmitted === 'function') onJobsSubmitted();
    } catch (e) {
      setError(`后台回测提交失败:${e.message}`);
      notify('error', `后台回测提交失败:${e.message}`);
    }
  }

  // ---- 基础回测(走后台任务,运行中可终止)----
  // 提交后台回测 → 每 800ms 轮询详情 → 完成/失败/取消后返回 {status, detail}。
  // 轮询以 ref 中的 job_id 为准,终止按钮只设置取消信号,由后端置 status=cancelled。
  const POLL_INTERVAL = 800;
  const POLL_TIMEOUT = 15 * 60 * 1000; // 15 分钟兜底,留足真实回测 + bundle 自动扩展时间

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function pollBasicJob(jid) {
    const deadline = Date.now() + POLL_TIMEOUT;
    while (Date.now() < deadline) {
      if (activeJobRef.current !== jid) {
        // 用户已清空 / 重新开始,放弃本次轮询
        return { status: 'aborted', detail: null };
      }
      let detail;
      try {
        detail = await api.getBacktestJob(jid);
      } catch (e) {
        // 网络抖动不立即失败,下轮重试(后端任务仍在跑)
        await sleep(POLL_INTERVAL);
        continue;
      }
      if (detail.status === 'completed') return { status: 'completed', detail };
      if (detail.status === 'cancelled') return { status: 'cancelled', detail };
      if (detail.status === 'failed') return { status: 'failed', detail };
      await sleep(POLL_INTERVAL);
    }
    return { status: 'timeout', detail: null };
  }

  async function cancelActiveJob() {
    const jid = activeJobRef.current;
    if (!jid || cancelling) return;
    setCancelling(true);
    try {
      const data = await api.cancelBacktestJob(jid);
      if (data?.ok) {
        notify('info', `终止信号已发送给基础回测(${jid}),即将停止。`);
      } else {
        notify('warn', '该回测已结束或无需终止。');
      }
    } catch (e) {
      notify('error', `终止回测失败:${e.message}`);
    } finally {
      setCancelling(false);
    }
  }

  // ---- 采用 AI 优化最优版本:写入编辑器(草稿自动同步)----
  function adoptBest(nextCode) {
    if (typeof nextCode !== 'string' || !nextCode.trim()) return;
    setCode(nextCode);
    notify('success', '已采用 AI 优化的最优版本,写入编辑器(草稿已同步)。');
  }

  // ---- K 线拉取(手动模式:/api/kline 直接查真实价日线)----
  async function fetchKline(oid) {
    setKlineLoading(true);
    setKlineError('');
    try {
      const data = await api.kline({ oid, start, end });
      setKlineCandles(Array.isArray(data?.candles) ? data.candles : []);
    } catch (e) {
      setKlineCandles(null);
      setKlineDraft(oid); // 出错时回填输入框,便于改后重试
      setKlineError(e.message);
    } finally {
      setKlineLoading(false);
    }
  }

  function submitKlineOid(e) {
    e.preventDefault();
    const value = klineDraft.trim().toUpperCase();
    if (!OID_STRICT_RE.test(value)) {
      setKlineError('标的代码格式应为 6 位数字 + 交易所后缀,如 000001.XSHE。');
      return;
    }
    setKlineOid(value);
    fetchKline(value);
  }

  // ---- 执行所选分析(按勾选项顺序;基础回测被拦/失败即短路)----
  async function runAnalyses() {
    // 与 AI 优化互斥:优化进行中不接受新任务(含编辑器 Ctrl/Cmd+Enter 快捷入口)
    if (optBusy) {
      setError('AI 自动优化进行中,请等待其完成后再执行所选分析。');
      return;
    }
    // 前端预检(与后端校验互补:格式类错误就地拦截),与后台回测共用
    const payload = buildPayload();
    if (!payload) return;

    setError('');
    setBtRes(null);
    setVerifyRes(null);
    setVerifyFail(null);
    setRobust({});
    setKlineCandles(null);
    setKlineError('');

    // 1) 基础回测(必选)——提交后台任务并轮询,运行中可「终止回测」
    let blocked = false;
    setPhase('basic');
    const pid = newProgressId();
    setProgressId(pid);
    setProgressActive(true);
    try {
      const submitted = await api.submitBacktestJob(payload, pid);
      const jid = submitted?.job_id;
      if (!jid) throw new Error('后端未返回 job_id,无法跟踪基础回测。');
      activeJobRef.current = jid;
      setActiveJobId(jid);
      setCancelling(false);

      const outcome = await pollBasicJob(jid);
      activeJobRef.current = '';
      setActiveJobId('');

      if (outcome.status === 'aborted') {
        // 用户清空 / 重新开始:静默退出,不写结果
        setPhase('');
        return;
      }
      if (outcome.status === 'cancelled') {
        setBtRes({ kind: 'cancelled', detail: '基础回测已被用户终止。' });
        notify('warn', '基础回测已终止,已跳过后续分析。');
        blocked = true;
      } else if (outcome.status === 'failed') {
        const detail = outcome.detail || {};
        const verdict = detail.error_verdict;
        if (verdict) {
          setBtRes({ kind: 'rejected', detail: detail.error || '策略校验未通过', verdict });
          notify('warn', '基础回测被校验拦截,已跳过后续分析。');
        } else {
          setBtRes({ kind: 'error', detail: detail.error || '回测执行失败' });
          notify('error', detail.error || '回测执行失败');
        }
        blocked = true;
      } else if (outcome.status === 'timeout') {
        setBtRes({ kind: 'error', detail: '基础回测超过 15 分钟仍未结束,请到「回测记录」查看。' });
        notify('error', '基础回测超时,请到「回测记录」查看进度。');
        blocked = true;
      } else {
        // completed:result 已是 /api/backtest 同构 payload
        const data = outcome.detail?.result || {};
        setBtRes({ kind: 'ok', data });
        notify(
          'success',
          `基础回测完成${data?.trades_count != null ? `,成交 ${data.trades_count} 笔` : ''}。`,
        );
        if (data?.bundle_extension?.extended) {
          const ext = data.bundle_extension;
          notify('info', `数据 bundle 已自动更新:${ext.prior.end} → ${ext.now.end}(拉取最新行情,旧数据已清理)。`);
        }
      }
    } catch (e) {
      activeJobRef.current = '';
      setActiveJobId('');
      setBtRes({ kind: 'error', detail: e.message, status: e.status });
      notify('error', e.message);
      blocked = true; // 提交失败 / 网络故障:后续分析无意义,短路
    }

    // 2) 分层验证(可选;两次回测,较慢)
    if (!blocked && doVerify) {
      setPhase('verify');
      const verifyPid = newProgressId();
      setProgressId(verifyPid);
      setProgressActive(true);
      try {
        const data = await api.verify(payload, verifyPid);
        setVerifyRes(data || {});
        const st = String(data?.status || '').toLowerCase();
        if (st === 'pass') notify('success', '分层验证完成:全部检查通过。');
        else if (st === 'fail') notify('error', '分层验证完成:存在未通过检查。');
        else notify('warn', '分层验证完成:存在警告级检查,详见对照表。');
      } catch (e) {
        if (e.data && e.data.verdict) {
          setVerifyFail({ kind: 'rejected', detail: e.message, verdict: e.data.verdict });
          notify('warn', '分层验证被校验拦截(422)。');
        } else {
          setVerifyFail({ kind: 'error', detail: e.message, status: e.status });
          notify('error', `分层验证失败:${e.message}`);
        }
        // 验证失败不阻断 K 线(行情查询与策略校验相互独立)
      }
    }

    // 2b) Layer 4 扩展(可选;各一次回测):滚动窗口稳定性 → 基础回测被拦/失败即短路
    for (const { kind, phase: phaseName, title } of ROBUST_ITEMS) {
      if (blocked || !(kind === 'walk_forward' ? doWalkforward : doRegimes)) continue;
      setPhase(phaseName);
      const robustPid = newProgressId();
      setProgressId(robustPid);
      setProgressActive(true);
      try {
        const data = await (kind === 'walk_forward' ? api.verifyWalkforward : api.verifyRegimes)(payload, robustPid);
        setRobust((r) => ({ ...r, [kind]: { res: data || {} } }));
        const st = String(data?.status || '').toLowerCase();
        if (st === 'pass') notify('success', `${title}完成:全部检查通过。`);
        else if (st === 'fail') notify('error', `${title}完成:存在未通过检查。`);
        else if (st === 'insufficient') notify('warn', `${title}完成:区间不足,无法下结论。`);
        else notify('warn', `${title}完成:存在警告级检查,详见判定规则。`);
      } catch (e) {
        if (e.data && e.data.verdict) {
          setRobust((r) => ({ ...r, [kind]: { fail: { kind: 'rejected', detail: e.message, verdict: e.data.verdict } } }));
          notify('warn', `${title}被校验拦截(422)。`);
        } else {
          setRobust((r) => ({ ...r, [kind]: { fail: { kind: 'error', detail: e.message, status: e.status } } }));
          notify('error', `${title}失败:${e.message}`);
        }
        // 单项失败不阻断后续分析
      }
    }

    // 3) K 线行情(可选;标的优先从代码正则提取)
    if (doKline) {
      setPhase('kline');
      const oid = autoOid || extractOid(code);
      if (oid) {
        setKlineOid(oid);
        await fetchKline(oid);
      } else {
        // 提取不到:展示输入框,由用户填写后单独加载
        setKlineOid('');
        setKlineDraft('');
        setKlineCandles(null);
        setKlineError('');
      }
    }

    setPhase('');
  }

  // loading 文案:分步展示当前正在执行的分析
  function phaseLabel() {
    switch (phase) {
      case 'basic':
        return activeJobId ? '回测中…(可终止)' : '回测中…';
      case 'verify':
        return '分层验证中…(较慢)';
      case 'walkforward':
        return '滚动稳定性分析中…';
      case 'regimes':
        return '市场状态分段中…';
      case 'kline':
        return '拉取 K 线…';
      default:
        return '执行所选分析';
    }
  }

  // 分步进度:每个勾选项的状态(待执行/执行中/完成/被拦截/失败)
  const progressItems = [];
  {
    const basicState = running && phase === 'basic'
      ? 'running'
      : btRes
        ? btRes.kind === 'ok'
          ? 'done'
          : btRes.kind === 'rejected'
            ? 'rejected'
            : 'failed'
        : 'pending';
    progressItems.push({ label: '基础回测', state: basicState });
    if (doVerify) {
      const st = running && phase === 'verify'
        ? 'running'
        : verifyRes
          ? 'done'
          : verifyFail
            ? verifyFail.kind === 'rejected'
              ? 'rejected'
              : 'failed'
            : 'pending';
      progressItems.push({ label: '分层验证', state: st });
    }
    for (const { kind, label, phase: phaseName } of ROBUST_ITEMS) {
      if (!(kind === 'walk_forward' ? doWalkforward : doRegimes)) continue;
      const entry = robust[kind];
      const st = running && phase === phaseName
        ? 'running'
        : entry?.res
          ? 'done'
          : entry?.fail
            ? (entry.fail.kind === 'rejected' ? 'rejected' : 'failed')
            : 'pending';
      progressItems.push({ label, state: st });
    }
    if (doKline) {
      const st = running && phase === 'kline'
        ? 'running'
        : klineLoading
          ? 'running'
          : klineCandles
            ? 'done'
            : klineError
              ? 'failed'
              : 'pending';
      progressItems.push({ label: 'K 线行情', state: st });
    }
  }

  const hasAnyResult = !!(btRes || verifyRes || verifyFail || Object.keys(robust).length
    || klineCandles || klineError || klineLoading);

  function clearAll() {
    setCode('');
    setBtRes(null);
    setVerifyRes(null);
    setVerifyFail(null);
    setRobust({});
    setKlineOid('');
    setKlineDraft('');
    setKlineCandles(null);
    setKlineLoading(false);
    setKlineError('');
    setError('');
    setSaveName('');
    setSlippage('');
    setVolumePercent('');
    setAdvOpen(false);
    setProgressId('');
    setProgressActive(false);
    activeJobRef.current = '';
    setActiveJobId('');
  }

  // 超时/连接类错误附加场景提示
  const isTimeoutish = /超时|无法连接/.test(error);

  return (
    <>
      {/* ---- 编辑 + 设置面板 ---- */}
      <section className="panel">
        <div className="panel-head">
          <h2>策略工坊 · 手动模式</h2>
          <div className="panel-actions">
            <button
              type="button"
              className="btn btn-ghost"
              onClick={clearAll}
              disabled={busy}
              title="清空编辑器与本次结果(不影响本地策略库)"
            >
              清空
            </button>
          </div>
        </div>

        {/* 顶部说明条 */}
        <div className="studio-note">
          策略工坊 = 手动模式:自己写代码,自己选回测与分析;所有回测仍经四层校验(保守参数强制)。基础回测运行中可随时点「终止回测」。
        </div>

        {/* 编辑器工具行:模板下拉 + 策略名 + 保存 */}
        <div className="form-row form-row-wrap studio-editor-tools">
          <label className="field">
            <span>模板</span>
            <select
              className="studio-select"
              value={templateKey}
              onChange={onTemplateSelect}
              disabled={busy}
              title="载入起步代码:空白模板 / 双均线择时 / RSI 超卖"
            >
              <option value="">载入模板…</option>
              {STUDIO_TEMPLATES.map((t) => (
                <option key={t.key} value={t.key}>
                  {t.name}
                </option>
              ))}
            </select>
          </label>
          <input
            className="studio-save-input"
            placeholder="策略名(保存到本地库)"
            value={saveName}
            disabled={busy}
            onChange={(e) => setSaveName(e.target.value)}
            aria-label="策略名"
          />
          <button
            type="button"
            className="btn btn-ghost"
            onClick={saveStrategy}
            disabled={busy}
            title="把当前代码按策略名保存到浏览器本地策略库(同名覆盖)"
          >
            保存
          </button>
        </div>

        {/* 代码编辑器(行号 + Tab 缩进) */}
        <CodeEditor
          value={code}
          onChange={setCode}
          placeholder="在此编写 RQAlpha 策略(含 init / handle_bar);可先从上方模板载入起步代码…"
          onCtrlEnter={runAnalyses}
        />
        <div className="form-hint">
          Tab 键插入 4 空格;编辑内容自动存为草稿(localStorage: aquant_studio_draft),刷新后自动恢复。
        </div>

        {/* 本地策略库 */}
        <div className="studio-lib">
          <div className="studio-lib-head">
            本地策略库({library.length})
            <span className="studio-lib-note mono">localStorage: aquant_studio_strategies</span>
          </div>
          {library.length === 0 ? (
            <div className="studio-lib-empty">
              暂无已保存策略:填写策略名后点「保存」,即可跨会话复用(载入 / 导出 .py / 删除)。
            </div>
          ) : (
            <ul className="studio-lib-list">
              {library.map((item) => (
                <li key={`${item.name}-${item.ts}`} className="studio-lib-item">
                  <span className="studio-lib-name" title={item.name}>
                    {item.name}
                  </span>
                  <span className="studio-lib-ts mono">{fmtTs(item.ts)}</span>
                  <span className="studio-lib-btns">
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => loadStrategy(item)}
                      disabled={busy}
                      title="载入到编辑器(覆盖前会确认)"
                    >
                      载入
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      onClick={() => exportStrategy(item)}
                      disabled={busy}
                      title={`导出 ${sanitizeFilename(item.name)}.py 下载`}
                    >
                      导出 .py
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost studio-lib-del"
                      onClick={() => deleteStrategy(item.name)}
                      disabled={busy}
                      title="从本地策略库删除"
                    >
                      删除
                    </button>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>

        {/* 回测设置 */}
        <div className="studio-settings">
          <div className="studio-settings-title">回测设置</div>
          <div className="form-row form-row-wrap">
            <label className="field field-date">
              <span>起始</span>
              <input
                type="date"
                value={start}
                disabled={busy}
                onChange={(e) => setStart(e.target.value)}
              />
            </label>
            <label className="field field-date">
              <span>结束</span>
              <input
                type="date"
                value={end}
                disabled={busy}
                onChange={(e) => setEnd(e.target.value)}
              />
            </label>
            <label className="field">
              <span>初始资金</span>
              <input
                className="studio-num-input mono"
                type="number"
                min="1"
                step="10000"
                value={cash}
                disabled={busy}
                onChange={(e) => setCash(e.target.value)}
                aria-label="初始资金"
              />
            </label>
            <label className="field">
              <span>A股基准</span>
              <input
                className="studio-benchmark-input mono"
                list="benchmark-oid-options"
                value={benchmark}
                disabled={busy}
                onChange={(e) => setBenchmark(e.target.value)}
                placeholder="000001.XSHG(默认上证指数)"
                aria-label="A股基准"
                title="任意 bundle 内合约均可作基准:上证指数 / 沪深300 / 标的池内任意个股或 ETF;填 none 不设基准,留空用默认"
              />
              <datalist id="benchmark-oid-options">
                {BENCHMARK_PRESETS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
                {STOCK_POOL.map((s) => (
                  <option key={s.oid} value={s.oid}>
                    {s.name}
                  </option>
                ))}
              </datalist>
            </label>
          </div>

          {/* 高级(保守参数覆盖)折叠区 */}
          <button
            type="button"
            className="kline-toggle studio-adv-toggle"
            onClick={() => setAdvOpen((o) => !o)}
            aria-expanded={advOpen}
          >
            <span className="kline-toggle-title">高级(保守参数覆盖,可选)</span>
            <span className="kline-toggle-arrow" aria-hidden="true">
              {advOpen ? '▾' : '▸'}
            </span>
          </button>
          {advOpen && (
            <div className="studio-adv-body">
              <div className="form-row form-row-wrap">
                <label className="field">
                  <span>滑点</span>
                  <input
                    className="studio-num-input mono"
                    type="number"
                    step="0.001"
                    min="0"
                    placeholder="平台默认 0.002"
                    value={slippage}
                    disabled={busy}
                    onChange={(e) => setSlippage(e.target.value)}
                    aria-label="滑点"
                  />
                </label>
                <label className="field">
                  <span>成交量占比</span>
                  <input
                    className="studio-num-input mono"
                    type="number"
                    step="0.01"
                    min="0"
                    placeholder="平台默认(≤0.2)"
                    value={volumePercent}
                    disabled={busy}
                    onChange={(e) => setVolumePercent(e.target.value)}
                    aria-label="成交量占比"
                  />
                </label>
              </div>
              <div className="form-hint">
                留空 = 平台默认(保守)。仅允许更保守:滑点 ≥ 0.002、成交量占比 ≤ 0.2;
                填写后随 overrides 发送(如 {'{ sys_simulation: { slippage: 0.005, volume_percent: 0.1 } }'}),
                激进值会被后端 422 拦截并在此展示原因。
              </div>
            </div>
          )}
        </div>

        {/* AI 自动优化区:基于当前编辑器代码一键发起(优化器自带基线,无需先执行回测);
            与主分析双向互斥(优化中禁用"执行所选分析",反之亦然) */}
        <OptimizePanel
          code={code}
          start={start}
          end={end}
          cash={cash}
          overrides={buildOverrides()}
          disabled={running}
          onBusyChange={setOptBusy}
          onAdopt={adoptBest}
          notify={notify}
        />

        {/* 分析方式自选 */}
        <div className="studio-analyses">
          <div className="studio-settings-title">分析方式(提交时执行勾选项,至少一项)</div>
          <div className="form-row form-row-wrap studio-check-row">
            <label className="checkbox" title="基础回测为必选项:返回收益图(策略 vs 基准)、指标卡、策略代码与校验发现">
              <input type="checkbox" checked disabled readOnly />
              基础回测(/api/backtest)→ 收益图 + 指标 + findings
            </label>
            <label className="checkbox" title="分层验证:样本内/样本外对照 + 规则检查 + 随机基准 + 模拟盘清单(两次回测,较慢)">
              <input
                type="checkbox"
                checked={doVerify}
                disabled={busy}
                onChange={(e) => setDoVerify(e.target.checked)}
              />
              分层验证(Layer 4,较慢:两次回测)
            </label>
            <label className="checkbox" title="滚动窗口稳定性:把区间切成连续测试窗(默认观察期 126 天 / 窗口 21 天),逐窗对比策略与基准的超额、回撤、波动,并按固定规则判定(一次回测)">
              <input
                type="checkbox"
                checked={doWalkforward}
                disabled={busy}
                onChange={(e) => setDoWalkforward(e.target.checked)}
              />
              滚动稳定性(Layer 4 扩展:一次回测)
            </label>
            <label className="checkbox" title="市场状态分段:按基准相对 60 日均线的位置把交易日分为上行 / 震荡 / 下行,分段统计策略与基准的收益、回撤(一次回测)">
              <input
                type="checkbox"
                checked={doRegimes}
                disabled={busy}
                onChange={(e) => setDoRegimes(e.target.checked)}
              />
              市场状态分段(Layer 4 扩展:一次回测)
            </label>
            <label className="checkbox" title="K 线行情:标的自动从代码识别,识别不到时给输入框">
              <input
                type="checkbox"
                checked={doKline}
                disabled={busy}
                onChange={(e) => setDoKline(e.target.checked)}
              />
              K 线行情(/api/kline)
            </label>
          </div>
        </div>

        {/* 提交行 */}
        <div className="form-row studio-submit-row">
          <button
            type="button"
            className="btn btn-primary"
            onClick={runAnalyses}
            disabled={busy}
            title="按勾选顺序执行:基础回测 → 分层验证 → 滚动稳定性 → 市场状态分段 → K 线"
          >
            {running ? (
              <>
                <i className="spinner" aria-hidden="true" />
                {phaseLabel()}
              </>
            ) : (
              '执行所选分析'
            )}
          </button>
          {phase === 'basic' && activeJobId && (
            <button
              type="button"
              className="btn btn-ghost studio-cancel-btn"
              onClick={cancelActiveJob}
              disabled={cancelling}
              title="终止正在运行的基础回测(停止后台回测子进程)"
            >
              {cancelling ? '终止中…' : '终止回测'}
            </button>
          )}
          <button
            type="button"
            className="btn btn-ghost"
            onClick={submitBackground}
            disabled={busy}
            title="提交到后台执行,不阻塞页面;进度与结果在「回测记录」查看,可随时终止"
          >
            后台回测
          </button>
          <span className="studio-submit-hint">
            Ctrl / Cmd + Enter 快捷执行;基础回测运行中可点「终止回测」;后台回测到「回测记录」查看
          </span>
        </div>

        {/* 实时进度与日志(基础回测/后台回测运行中及完成后回看) */}
        {progressId && (running || progressActive) && (
          <ProgressPanel progressId={progressId} active={progressActive} />
        )}

        {/* 分步进度 */}
        {(running || hasAnyResult) && (
          <div className="studio-progress" aria-live="polite">
            {progressItems.map((it) => (
              <span key={it.label} className={`studio-progress-item st-${it.state}`}>
                {it.state === 'running' ? (
                  <i className="spinner" aria-hidden="true" />
                ) : (
                  <span className="studio-progress-icon" aria-hidden="true">
                    {it.state === 'done'
                      ? '✓'
                      : it.state === 'rejected'
                        ? '⚠'
                        : it.state === 'failed'
                          ? '✗'
                          : '·'}
                  </span>
                )}
                {it.label}
                {it.state === 'running'
                  ? phase === 'verify'
                    ? '(较慢)'
                    : ''
                  : ''}
              </span>
            ))}
          </div>
        )}

        {/* 网络 / HTTP 错误条(同时已 toast) */}
        {error && (
          <div className="error-bar" role="alert">
            <span className="bar-icon">✗</span>
            <span>{error}</span>
            <button
              type="button"
              className="bar-close"
              onClick={() => setError('')}
              aria-label="关闭"
            >
              ✕
            </button>
          </div>
        )}
        {error && isTimeoutish && (
          <div className="form-hint studio-err-hint">
            提示:分层验证需两次回测(约 5~20 秒,真实 bundle 更慢);后端超时后可直接重试。
          </div>
        )}

        {/* K 线手动输入:勾选了 K 线且标的识别不到 / 上次查询报错 */}
        {doKline && (!klineOid || klineError) && (
          <form className="kline-oid-form" onSubmit={submitKlineOid}>
            {!autoOid && (
              <span className="studio-kline-hint">代码中未识别到标的(形如 000001.XSHE),请输入:</span>
            )}
            <input
              className="kline-oid-input mono"
              value={klineDraft}
              placeholder="标的代码,如 000001.XSHE"
              onChange={(e) => setKlineDraft(e.target.value)}
              aria-label="K 线标的代码"
            />
            <button type="submit" className="btn btn-ghost" disabled={klineLoading || busy}>
              加载 K 线
            </button>
          </form>
        )}
      </section>

      {/* ---- 结果面板 ---- */}
      <section className="panel">
        {!hasAnyResult && (
          <div className="arena-empty">
            <div className="arena-empty-main">编辑策略 → 选分析方式 → 执行所选分析</div>
            <div className="arena-empty-sub">
              可从「模板」下拉载入起步代码;保存后的策略在本地策略库随时载入。结果将展示在这里。
            </div>
          </div>
        )}

        {/* 基础回测:200 → 收益图(策略 vs 基准)+ 指标卡 + 校验发现 + 策略代码 */}
        {btRes?.kind === 'ok' && (
          <section className="backtest-result">
            <div className="verdict-head">
              <span className={`badge ${btRes.data.passed ? 'badge-pass' : 'badge-fail'}`}>
                {btRes.data.passed ? '✓ 基础回测完成' : '✗ 回测异常'}
              </span>
              <span className="verdict-counts mono">成交笔数 {btRes.data.trades_count ?? '—'}</span>
            </div>
            {/* 收益图:策略净值 + A股基准对照线 + 回撤阴影带 + 交易标记(可拖高度) */}
            <NetValueChart
              series={btRes.data.portfolio_series}
              benchmarkSeries={btRes.data.benchmark_series}
              benchmarkLabel={
                btRes.data.benchmark && btRes.data.benchmark !== 'none'
                  ? `A股基准(${btRes.data.benchmark_label || btRes.data.benchmark})`
                  : ''
              }
              trades={btRes.data.trades}
            />
            <MonthlyReturnsTable series={btRes.data.portfolio_series} />
            <AttributionPanel attribution={btRes.data.attribution} />
            <TrackingPanel items={btRes.data.tracking} />
            <DataProvenance result={btRes.data} />
            <MetricsCards metrics={btRes.data.metrics} />
            <TradesTable trades={btRes.data.trades} />
            <DailyHoldingsPanel dailyHoldings={btRes.data.daily_holdings} />
            <RunLogPanel runLog={btRes.data.run_log} />
            {btRes.data.verdict && (
              <>
                <div className="verdict-counts mono sub-head">校验结论(四层校验)</div>
                <FindingsList findings={btRes.data.verdict.findings} emptyText="无发现。" />
              </>
            )}
            {code.trim() && <CodeBlock code={code} title="本次执行的策略代码" />}
          </section>
        )}

        {/* 基础回测:422 拦截 → 拦截条 + findings */}
        {btRes?.kind === 'rejected' && (
          <section className="backtest-result">
            <div className="warn-bar" role="alert">
              <span className="bar-icon">⚠</span>
              <span>基础回测被运行时校验拦截:{btRes.detail}</span>
            </div>
            <FindingsList findings={btRes.verdict?.findings} emptyText="无发现。" />
          </section>
        )}

        {/* 基础回测:用户终止 */}
        {btRes?.kind === 'cancelled' && (
          <section className="backtest-result">
            <div className="warn-bar" role="alert">
              <span className="bar-icon">⨯</span>
              <span>{btRes.detail}</span>
            </div>
          </section>
        )}

        {/* 基础回测:400 bundle 缺失 / 5xx / 超时 */}
        {btRes?.kind === 'error' && (
          <section className="backtest-result">
            <div className="error-bar" role="alert">
              <span className="bar-icon">✗</span>
              <span>基础回测失败:{btRes.detail}</span>
            </div>
            {btRes.status === 400 && (
              <div className="form-hint studio-err-hint">
                本机回测需要数据 bundle:请以 AQUANT_BUNDLE_PATH 指向已构建的 bundle 启动后端
                (构建方式见 README / python -m aquant.data.build_bundle --help)。
              </div>
            )}
          </section>
        )}

        {/* 分层验证:200 → VerifyResult(徽章 + IS/OOS 对照 + checks + 随机基准 + 清单) */}
        {verifyRes && <VerifyResult data={verifyRes} />}

        {/* 分层验证:422 拦截 / 失败 */}
        {verifyFail?.kind === 'rejected' && (
          <section className="backtest-result">
            <div className="warn-bar" role="alert">
              <span className="bar-icon">⚠</span>
              <span>分层验证被运行时校验拦截:{verifyFail.detail}</span>
            </div>
            <FindingsList findings={verifyFail.verdict?.findings} emptyText="无发现。" />
          </section>
        )}
        {verifyFail?.kind === 'error' && (
          <section className="backtest-result">
            <div className="error-bar" role="alert">
              <span className="bar-icon">✗</span>
              <span>分层验证失败:{verifyFail.detail}</span>
            </div>
          </section>
        )}

        {/* Layer 4 扩展:滚动窗口稳定性 / 市场状态分段(200 → RobustnessResult;422 / 失败 → 提示条) */}
        {ROBUST_ITEMS.map(({ kind, title }) => {
          const entry = robust[kind];
          if (!entry) return null;
          if (entry.res) return <RobustnessResult key={kind} kind={kind} data={entry.res} />;
          if (entry.fail?.kind === 'rejected') {
            return (
              <section key={kind} className="backtest-result">
                <div className="warn-bar" role="alert">
                  <span className="bar-icon">⚠</span>
                  <span>{title}被运行时校验拦截:{entry.fail.detail}</span>
                </div>
                <FindingsList findings={entry.fail.verdict?.findings} emptyText="无发现。" />
              </section>
            );
          }
          return (
            <section key={kind} className="backtest-result">
              <div className="error-bar" role="alert">
                <span className="bar-icon">✗</span>
                <span>{title}失败:{entry.fail?.detail}</span>
              </div>
            </section>
          );
        })}

        {/* K 线(标的行情) */}
        {doKline && (
          <section className="studio-kline">
            <div className="sub-head">K 线(标的行情)</div>
            {klineOid && !klineError && (
              <div className="kline-meta mono">
                {klineOid} · {start} ~ {end}
              </div>
            )}
            {klineLoading && (
              <div className="kline-status">
                <i className="spinner" aria-hidden="true" />
                K 线加载中…
              </div>
            )}
            {!klineLoading && !klineError && Array.isArray(klineCandles) && klineCandles.length === 0 && (
              <div className="kline-status kline-empty">区间内无行情数据(可能全部停牌或日期越界)。</div>
            )}
            <KlineChart candles={klineCandles} />
          </section>
        )}
      </section>
    </>
  );
}

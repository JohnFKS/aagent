// Layer 4 扩展结果渲染:滚动窗口稳定性(/api/verify/walkforward)与市场状态分段
// (/api/verify/regimes)。数字全部由后端确定性计算(aquant.verify.robustness),前端只渲染;
// 后端字段都可能缺失,按防御式渲染(缺什么显示什么,不崩)。
import { useState } from 'react';
import { formatValue } from './MetricsCards.jsx';

// status → 徽章样式与文案(insufficient = 区间不够长,无法下结论)
const STATUS_META = {
  pass: { cls: 'badge-pass', icon: '✓', label: '通过' },
  warning: { cls: 'badge-warn', icon: '⚠', label: '有警告' },
  fail: { cls: 'badge-fail', icon: '✗', label: '未通过' },
  insufficient: { cls: 'badge-warn', icon: '○', label: '区间不足' },
};

const TITLES = { walk_forward: '滚动窗口稳定性', regime: '市场状态分段压力测试' };

const REGIME_ROWS = [
  { key: 'up', label: '上行' },
  { key: 'side', label: '震荡' },
  { key: 'down', label: '下行' },
];

const num = (v) => (v == null || v === '' || !Number.isFinite(Number(v)) ? null : Number(v));

// 带符号百分比(A 股语义:正红负绿)
function pctSigned(v) {
  const n = num(v);
  if (n === null) return <td className="mono">—</td>;
  return <td className={`mono ${n > 0 ? 'm-up' : n < 0 ? 'm-down' : ''}`.trim()}>{formatValue('percent', n)}</td>;
}

function pctPlain(v) {
  return <td className="mono">{formatValue('percent', v)}</td>;
}

function integer(v) {
  return <td className="mono">{v == null ? '—' : formatValue('int', v)}</td>;
}

function scalarToText(v) {
  if (v === undefined || v === null || v === '') return '—';
  if (typeof v === 'boolean') return v ? '是' : '否';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : String(Number(v.toFixed(6)));
  if (Array.isArray(v)) return v.join('、');
  return String(v);
}

function WalkForwardTable({ data }) {
  const windows = Array.isArray(data?.windows) ? data.windows : [];
  if (!windows.length) {
    return (
      <div className="findings-empty">
        区间不够长:按「观察期 {data?.train_days ?? '—'} 天 / 测试窗 {data?.test_days ?? '—'} 天」切不出测试窗,
        请把起止日期拉长(建议 2 年以上)或缩短窗口参数。
      </div>
    );
  }
  return (
    <div className="arena-table-wrap">
      <table className="arena-table studio-table">
        <thead>
          <tr>
            <th>#</th>
            <th>测试窗</th>
            <th>策略收益</th>
            <th>基准收益</th>
            <th>超额</th>
            <th>窗内回撤</th>
            <th>年化波动</th>
            <th>平仓笔数</th>
            <th>交易胜率</th>
          </tr>
        </thead>
        <tbody>
          {windows.map((w, i) => (
            <tr key={w?.index ?? i}>
              <td className="mono">{w?.index ?? i + 1}</td>
              <td className="mono">{w?.test_start || '—'} ~ {w?.test_end || '—'}</td>
              {pctSigned(w?.strategy_return)}
              {pctSigned(w?.benchmark_return)}
              {pctSigned(w?.excess)}
              {pctPlain(w?.max_drawdown)}
              {pctPlain(w?.volatility)}
              {integer(w?.closed_trades)}
              {pctPlain(w?.trade_win_rate)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function RegimeTable({ data }) {
  const regimes = data?.regimes && typeof data.regimes === 'object' ? data.regimes : {};
  const hasAny = REGIME_ROWS.some(({ key }) => (regimes[key]?.days || 0) > 0);
  return (
    <>
      <div className="arena-table-wrap">
        <table className="arena-table studio-table">
          <thead>
            <tr>
              <th>市场状态</th>
              <th>交易日</th>
              <th>占比</th>
              <th>策略收益</th>
              <th>基准收益</th>
              <th>超额</th>
              <th>日胜率</th>
              <th>年化波动</th>
              <th>策略回撤</th>
              <th>基准回撤</th>
              <th>平仓笔数</th>
            </tr>
          </thead>
          <tbody>
            {REGIME_ROWS.map(({ key, label }) => {
              const seg = regimes[key] || {};
              return (
                <tr key={key}>
                  <td className="studio-table-label">{label}</td>
                  {integer(seg.days)}
                  {pctPlain(seg.share)}
                  {pctSigned(seg.strategy_return)}
                  {pctSigned(seg.benchmark_return)}
                  {pctSigned(seg.excess)}
                  {pctPlain(seg.daily_win_rate)}
                  {pctPlain(seg.volatility)}
                  {pctPlain(seg.max_drawdown)}
                  {pctPlain(seg.benchmark_max_drawdown)}
                  {integer(seg.closed_trades)}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="verdict-counts mono">
        按基准相对 {data?.ma_days ?? '—'} 日均线的偏离划分(阈值 ±{formatValue('percent', data?.band)})
        {hasAny ? '' : ';区间内没有可统计的市场状态'}
        {data?.warmup_days ? `;预热期 ${data.warmup_days} 天不参与统计` : ''}
      </div>
    </>
  );
}

function SummaryChips({ items }) {
  const chips = items.filter(([, v]) => v !== undefined && v !== null);
  if (!chips.length) return null;
  return (
    <div className="studio-extras mono">
      {chips.map(([k, v]) => (
        <span key={k} className="studio-extra-chip">
          {k} = {typeof v === 'number' && k !== '最长连续跑输窗口数' ? formatValue('percent', v) : scalarToText(v)}
        </span>
      ))}
    </div>
  );
}

export default function RobustnessResult({ kind, data }) {
  const [reportOpen, setReportOpen] = useState(false);
  const status = String(data?.status || '').toLowerCase();
  const meta = STATUS_META[status] || STATUS_META.warning;
  const checks = Array.isArray(data?.checks) ? data.checks : [];
  const report = typeof data?.report === 'string' ? data.report : '';
  const summary = data?.summary && typeof data.summary === 'object' ? data.summary : null;

  const chips = kind === 'walk_forward' && summary
    ? [
        ['跑赢基准窗口占比', summary.win_rate],
        ['正收益窗口占比', summary.positive_rate],
        ['窗口超额均值', summary.mean_excess],
        ['窗口超额标准差', summary.std_excess],
        ['最长连续跑输窗口数', summary.max_losing_streak],
        ['收益集中度', summary.profit_concentration],
      ]
    : [];

  return (
    <section className="studio-verify" aria-label={`${TITLES[kind] || '稳健性'}结果`}>
      <div className="verdict-head">
        <span className={`badge ${meta.cls}`}>
          {meta.icon} {TITLES[kind] || '稳健性分析'}{meta.label}
        </span>
        <span className="verdict-counts mono">
          {data?.start || '—'} ~ {data?.end || '—'}
          {kind === 'walk_forward' && data?.window_count != null
            ? ` · ${data.window_count} 个测试窗(观察期 ${data.train_days} 天 / 窗口 ${data.test_days} 天)`
            : ''}
        </span>
        {checks.length > 0 && (
          <span className="verdict-counts mono">
            检查 {checks.filter((c) => c?.passed).length}/{checks.length} 通过
          </span>
        )}
      </div>

      {kind === 'walk_forward' ? <WalkForwardTable data={data} /> : <RegimeTable data={data} />}
      <SummaryChips items={chips} />

      {checks.length > 0 && (
        <>
          <div className="sub-head">判定规则({checks.length}项,阈值全部展示)</div>
          <ul className="studio-checks">
            {checks.map((c, i) => (
              <li key={i} className={`studio-check ${c?.passed ? 'studio-check-pass' : 'studio-check-fail'}`}>
                <span className="studio-check-icon" aria-hidden="true">{c?.passed ? '✓' : '✗'}</span>
                <div className="studio-check-body">
                  <div className="studio-check-line">
                    <code className="mono">{String(c?.rule || 'unknown.rule')}</code>
                    <span className="mono studio-check-value">
                      值 {scalarToText(c?.value)} · 阈值 {scalarToText(c?.threshold)}
                    </span>
                  </div>
                  {c?.note ? <div className="studio-check-note">{String(c.note)}</div> : null}
                </div>
              </li>
            ))}
          </ul>
        </>
      )}

      {report ? (
        <div className="studio-report">
          <button
            type="button"
            className="code-toggle"
            onClick={() => setReportOpen((o) => !o)}
            aria-expanded={reportOpen}
          >
            <i className={`caret${reportOpen ? ' caret-open' : ''}`} aria-hidden="true">▸</i>
            <span>报告全文</span>
          </button>
          {reportOpen && <pre className="studio-report-pre mono">{report}</pre>}
        </div>
      ) : null}
    </section>
  );
}

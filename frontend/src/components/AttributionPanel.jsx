// 归因诊断面板:展示后端对一次回测的确定性归因 —— 最差回撤区间(对照基准)、
// 最差 / 最好交易(FIFO 配对的已平仓交易)、最差 / 最好月份、成交统计与规则线索。
// 数据来自 /api/backtest、/api/chat、后台任务结果的 attribution,以及会话版本快照里的
// 精简归因(backtest.attribution);全部由后端纯函数计算,前端只渲染,不做任何推断。
// 无归因(净值序列不足两点或未回测)时不渲染;折叠展示,放在月度收益表下方。
import { useState } from 'react';

function num(v) {
  const n = Number(v);
  return v == null || !Number.isFinite(n) ? null : n;
}

function pct(v, digits = 1) {
  const n = num(v);
  if (n === null) return '—';
  return `${n >= 0 ? '+' : ''}${(n * 100).toFixed(digits)}%`;
}

// 不带正号的百分比(回撤深度、收益率列)
function pctPlain(v, digits = 1) {
  const n = num(v);
  return n === null ? '—' : `${(n * 100).toFixed(digits)}%`;
}

function money(v) {
  const n = num(v);
  if (n === null) return '—';
  return `${n >= 0 ? '+' : ''}${Math.round(n).toLocaleString('zh-CN')}`;
}

function signCls(v) {
  const n = num(v);
  if (n === null || n === 0) return '';
  return n > 0 ? 'pnl-up' : 'pnl-down';
}

function Stat({ label, value, className = '' }) {
  return (
    <span className="attr-stat">
      <span className="attr-stat-label">{label}</span>
      <span className={`attr-stat-value mono ${className}`}>{value}</span>
    </span>
  );
}

export default function AttributionPanel({ attribution, defaultOpen = false }) {
  const [open, setOpen] = useState(defaultOpen);
  const attr = attribution && typeof attribution === 'object' ? attribution : null;
  if (!attr || !Array.isArray(attr.drawdowns)) return null;

  const drawdowns = attr.drawdowns;
  const worstDd = drawdowns[0] || null;
  const trades = attr.trades || {};
  const worst = Array.isArray(trades.worst) ? trades.worst : [];
  const worstMonths = (attr.worst_months || []).filter((m) => m);
  const bestMonths = (attr.best_months || []).filter((m) => m);
  const clues = (attr.clues || []).filter((c) => typeof c === 'string' && c);
  const closedCount = num(trades.closed_count) ?? 0;
  // 成交口径:集合竞价(次日开盘价)成交不经过滑点模型,折叠态也要看得到这个提示
  const auctionFills = num(attr.execution?.open_auction_fills) ?? 0;
  const missingSlippage = num(attr.execution?.missing_slippage);

  const recoveryText = (d) => {
    if (d.ongoing) return '仍未修复';
    return d.recovery_date ? `${d.recovery_date}(${d.days_to_recover ?? '—'} 个交易日)` : '—';
  };

  return (
    <details className="attr-wrap" open={open} onToggle={(e) => setOpen(e.target.open)}>
      <summary className="attr-summary">
        归因诊断
        <span className="attr-summary-hint mono">
          {worstDd ? `最大回撤 ${pctPlain(worstDd.depth)}` : '区间内无回撤'}
          {closedCount > 0 ? ` · 已平仓 ${closedCount} 笔` : ' · 无已平仓交易'}
          {auctionFills > 0
            ? ` · 集合竞价成交 ${auctionFills} 笔(未计滑点${missingSlippage === null ? '' : `,约 ${Math.round(missingSlippage).toLocaleString('zh-CN')} 元`})`
            : ''}
        </span>
      </summary>
      {open && (
        <div className="attr-body">
          <div className="attr-stats">
            <Stat label="区间收益" value={pct(attr.total_return)} className={signCls(attr.total_return)} />
            <Stat
              label="同期基准"
              value={attr.benchmark_total_return == null ? '—' : pct(attr.benchmark_total_return)}
              className={signCls(attr.benchmark_total_return)}
            />
            <Stat label="最大回撤" value={worstDd ? pctPlain(worstDd.depth) : '—'} />
            <Stat label="已平仓" value={closedCount ? `${closedCount} 笔` : '—'} />
            <Stat label="胜率" value={trades.win_rate == null ? '—' : pctPlain(trades.win_rate)} />
            <Stat
              label="盈亏比"
              value={trades.profit_loss_ratio == null ? '—' : Number(trades.profit_loss_ratio).toFixed(2)}
            />
            {trades.open_lots ? <Stat label="期末未平仓" value={`${trades.open_lots} 批`} /> : null}
          </div>

          {clues.length > 0 && (
            <ul className="attr-clues">
              {clues.map((c, i) => <li key={i}>{c}</li>)}
            </ul>
          )}

          <div className="attr-sub-head">最差回撤区间</div>
          <div className="attr-scroll">
            <table className="td-table mono attr-table">
              <thead>
                <tr>
                  <th>峰值日</th>
                  <th>谷底日</th>
                  <th className="num">回撤深度</th>
                  <th className="num">历时(交易日)</th>
                  <th className="num">基准同期</th>
                  <th>修复</th>
                </tr>
              </thead>
              <tbody>
                {drawdowns.map((d, i) => (
                  <tr key={`${d.peak_date}-${i}`}>
                    <td className="td-time">{d.peak_date}</td>
                    <td>{d.trough_date}</td>
                    <td className={`num ${signCls(d.depth)}`}>{pctPlain(d.depth)}</td>
                    <td className="num">{d.days_to_trough ?? '—'}</td>
                    <td className={`num ${signCls(d.benchmark_return)}`}>{pctPlain(d.benchmark_return)}</td>
                    <td>{recoveryText(d)}</td>
                  </tr>
                ))}
                {!drawdowns.length && (
                  <tr><td colSpan="6" className="range-filter-empty">区间内净值没有回撤</td></tr>
                )}
              </tbody>
            </table>
          </div>

          {worst.length > 0 && (
            <>
              <div className="attr-sub-head">最差交易(已平仓,含费用)</div>
              <div className="attr-scroll">
                <table className="td-table mono attr-table">
                  <thead>
                    <tr>
                      <th>标的</th>
                      <th>入场</th>
                      <th>出场</th>
                      <th className="num">数量</th>
                      <th className="num">买入价</th>
                      <th className="num">卖出价</th>
                      <th className="num">盈亏(元)</th>
                      <th className="num">收益率</th>
                      <th className="num">持有天数</th>
                    </tr>
                  </thead>
                  <tbody>
                    {worst.map((t, i) => (
                      <tr key={`${t.order_book_id}-${t.exit_date}-${i}`}>
                        <td className="td-oid">{t.order_book_id}</td>
                        <td className="td-time">{t.entry_date}</td>
                        <td className="td-time">{t.exit_date}</td>
                        <td className="num">{Number(t.quantity).toLocaleString('zh-CN')}</td>
                        <td className="num">{Number(t.entry_price).toFixed(3)}</td>
                        <td className="num">{Number(t.exit_price).toFixed(3)}</td>
                        <td className={`num ${signCls(t.pnl)}`}>{money(t.pnl)}</td>
                        <td className={`num ${signCls(t.return_pct)}`}>{pctPlain(t.return_pct)}</td>
                        <td className="num">{t.holding_days ?? '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}

          {(worstMonths.length > 0 || bestMonths.length > 0) && (
            <div className="attr-months">
              {worstMonths.length > 0 && (
                <span>
                  最差月份:
                  {worstMonths.map((m) => (
                    <span key={m.period} className={`mono ${signCls(m.return)}`}> {m.period} {pct(m.return)}</span>
                  ))}
                </span>
              )}
              {bestMonths.length > 0 && (
                <span>
                  最好月份:
                  {bestMonths.map((m) => (
                    <span key={m.period} className={`mono ${signCls(m.return)}`}> {m.period} {pct(m.return)}</span>
                  ))}
                </span>
              )}
            </div>
          )}
        </div>
      )}
      {!open && <div className="attr-collapsed-hint">点击展开回撤区间 / 最差交易 / 月度盈亏(后端确定性计算)</div>}
    </details>
  );
}

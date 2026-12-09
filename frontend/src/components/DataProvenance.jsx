// 数据出处条:收益数字旁边必须能看见它建立在什么数据上。
// 后端 /api/backtest、/api/backtests/{id} 返回 real_market_data / data_source_label /
// data_quality / data_snapshot / execution_caveats,这里只负责如实展示,不做判断。
import { useState } from 'react';

export default function DataProvenance({ result }) {
  const [open, setOpen] = useState(false);
  if (!result) return null;
  const real = result.real_market_data === true;
  const quality = result.data_quality || {};
  const bad = quality.ok === false;
  const label = result.data_source_label || (real ? '真实行情' : '数据出处未知');

  return (
    <div className={`prov-bar ${real && !bad ? 'prov-real' : 'prov-warn'}`}>
      <button type="button" className="prov-toggle" onClick={() => setOpen((v) => !v)}>
        <span className="prov-dot" />
        <strong>{label}</strong>
        {result.data_end && <span>数据截止 {result.data_end}</span>}
        {result.data_fresh === false && <span>已滞后 {result.data_days_behind ?? '—'} 天</span>}
        {bad && <span className="prov-error">质检未通过</span>}
        {result.data_snapshot && <span className="mono">快照 {result.data_snapshot}</span>}
        <span className="prov-more">{open ? '收起' : '口径详情'}</span>
      </button>
      {open && (
        <div className="prov-detail">
          <div>质检:{quality.ok === false ? `${quality.n_errors ?? '?'} 项错误` : (quality.ok ? '通过' : '未运行')}
            {quality.n_warnings ? ` · ${quality.n_warnings} 项警告` : ''}</div>
          {result.bundle_extension?.extended && (
            <div>数据已自动补齐至 {result.bundle_extension.now?.end}。</div>
          )}
          {(result.execution_caveats || []).map((c, i) => <div key={i}>· {c}</div>)}
          {!real && <div className="prov-error">当前为合成/随机行情,收益数字没有投资意义,不得用于实盘决策。</div>}
        </div>
      )}
    </div>
  );
}

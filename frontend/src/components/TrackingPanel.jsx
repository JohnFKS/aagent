// 下一步跟踪清单:后端 aquant.verify.tracking 规则表驱动的确定性诊断,
// 数据来自 /api/backtest、/api/chat、后台任务详情的 tracking 字段。
// 前端只按 kind 分组渲染,不做任何推断;老结果没有该字段时不渲染。
import { useState } from 'react';

const KIND_ORDER = ['信号', '风险', '成本', '口径', '验证'];

export default function TrackingPanel({ items }) {
  const [open, setOpen] = useState(false);
  const list = Array.isArray(items) ? items.filter((it) => it && it.label) : [];
  if (list.length === 0) return null;

  const groups = KIND_ORDER.map((kind) => ({
    kind,
    entries: list.filter((it) => it.kind === kind),
  })).filter((g) => g.entries.length > 0);

  return (
    <details className="attr-wrap track-wrap" open={open} onToggle={(e) => setOpen(e.target.open)}>
      <summary className="attr-summary">
        下一步跟踪清单 <span className="attr-summary-hint">{list.length} 条规则触发</span>
      </summary>
      <div className="attr-body track-body">
        {groups.map((group) => (
          <div key={group.kind}>
            <div className="attr-sub-head">{group.kind}</div>
            <ul className="track-list">
              {group.entries.map((it) => (
                <li key={it.key} className="track-item">
                  <strong>{it.label}</strong>
                  <span className="track-value mono">{String(it.value ?? '—')}</span>
                  <span className="track-note">{it.note}</span>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
    </details>
  );
}

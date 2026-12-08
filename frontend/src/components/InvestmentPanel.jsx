// 投研决策面板:四步选股模板生成 / 六角色决策 / 因子 IC 检验 / 高手经验蒸馏。
// 所有能力均由后端纯计算端点提供,生成代码仍要走四层校验,不绕过回测核心。
import { useState } from 'react';
import { api } from '../api.js';

const DEFAULT_CONFIG = JSON.stringify({
  universe: ['000001.XSHE', '600519.XSHG'],
  features: {
    '000001.XSHE': { momentum: 0.55, policy: 0.5, profit_growth: 0.45, roe: 0.12, pe_pct: 0.35, pb_pct: 0.3 },
    '600519.XSHG': { momentum: 0.65, policy: 0.5, profit_growth: 0.7, roe: 0.3, peg: 1.2 },
  },
}, null, 2);

const DEFAULT_FEATURES = JSON.stringify({
  a: { momentum: 0.8, policy: 0.7, profit_growth: 0.75, capital_flow: 0.6, roe: 0.28,
    gross_margin: 0.8, revenue_growth: 0.25, cashflow_quality: 0.9, peg: 1.1 },
  b: { momentum: 0.2, policy: 0.2, profit_growth: 0.2, roe: 0.02, pe_pct: 0.9 },
}, null, 2);

const DEFAULT_OBS = JSON.stringify({
  f1: Array.from({ length: 6 }, (_, d) => [1, 2, 3, 4].map((v, i) => ({
    date: `2024-01-${String(d + 1).padStart(2, '0')}`, oid: `s${i}`,
    value: v, forward_return: v / 100,
  }))).flat(),
}, null, 2);

const DEFAULT_TRADES = JSON.stringify([
  { 日期: '2024-01-02', 代码: '000001.XSHE', 方向: '买入', 数量: 100, 价格: 10, 行业: '银行', PE: 8 },
  { 日期: '2024-02-01', 代码: '000001.XSHE', 方向: '卖出', 数量: 100, 价格: 11 },
], null, 2);

function parseJson(text, label) {
  try {
    const value = JSON.parse(text);
    if (!value || typeof value !== 'object') throw new Error('必须是 JSON 对象或数组');
    return value;
  } catch (e) {
    throw new Error(`${label} 不是合法 JSON:${e.message}`);
  }
}

function VerdictLine({ result }) {
  if (!result) return null;
  const passed = result.passed;
  return (
    <div className={`verify-banner ${passed ? 'verify-pass' : 'verify-fail'}`}>
      {passed ? '✓ Layer 1 通过' : '✗ Layer 1 拦截'} · 错误 {result.verdict?.error_count ?? 0}
      / 警告 {result.verdict?.warning_count ?? 0}
    </div>
  );
}

export default function InvestmentPanel({ notify, onSeedStudio }) {
  const [configText, setConfigText] = useState(DEFAULT_CONFIG);
  const [generated, setGenerated] = useState(null);
  const [featuresText, setFeaturesText] = useState(DEFAULT_FEATURES);
  const [decision, setDecision] = useState(null);
  const [obsText, setObsText] = useState(DEFAULT_OBS);
  const [iterate, setIterate] = useState(null);
  const [tradesText, setTradesText] = useState(DEFAULT_TRADES);
  const [notes, setNotes] = useState('单票上限 10%,持有 30 天,偏好银行');
  const [distilled, setDistilled] = useState(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');

  const run = async (key, fn) => {
    setBusy(key);
    setError('');
    try {
      return await fn();
    } catch (e) {
      setError(e.message);
      notify('error', e.message);
      return null;
    } finally {
      setBusy('');
    }
  };

  const doGenerate = async () => {
    const result = await run('generate', async () => {
      const config = parseJson(configText, '策略配置');
      return api.strategyFromConfig({ config });
    });
    if (result) {
      setGenerated(result);
      notify('success', result.passed ? '策略代码已生成并通过 Layer 1。' : '已生成但未通过 Layer 1,请查看 findings。');
    }
  };

  const doDecide = async () => {
    const result = await run('decide', async () => {
      const features = parseJson(featuresText, '标的特征');
      return api.investmentDecide({ features });
    });
    if (result) setDecision(result);
  };

  const doIterate = async () => {
    const result = await run('iterate', async () => {
      const observations = parseJson(obsText, '因子观测');
      return api.evolutionIterate({ observations });
    });
    if (result) setIterate(result);
  };

  const doDistill = async () => {
    const result = await run('distill', async () => {
      const trades = parseJson(tradesText, '交割单');
      return api.evolutionDistill({ trades, notes });
    });
    if (result) setDistilled(result);
  };

  return (
    <section className="panel invest-panel">
      <div className="panel-head">
        <h2>投研决策与自进化</h2>
        <div className="panel-actions">
          <span className="form-hint">四步选股 · 六角色 · 因子迭代 · 经验蒸馏</span>
        </div>
      </div>

      {error && <div className="error-bar" role="alert"><span className="bar-icon">✗</span><span>{error}</span></div>}

      <div className="invest-grid">
        <div className="invest-card">
          <h3>① 四步选股模板 → 合规策略</h3>
          <p className="form-hint">配置行业/公司/估值/仓位权重;生成的策略只调用平台 API,默认过 Layer 1。</p>
          <textarea className="code-input mono" rows={12} spellCheck={false}
            value={configText} onChange={(e) => setConfigText(e.target.value)} aria-label="四步选股配置 JSON" />
          <div className="invest-actions">
            <button type="button" className="btn btn-primary" disabled={busy === 'generate'} onClick={doGenerate}>
              {busy === 'generate' ? '生成中…' : '生成并校验'}
            </button>
            {generated?.passed && (
              <button type="button" className="btn btn-ghost"
                onClick={() => onSeedStudio?.(generated.code)}>送入策略工坊</button>
            )}
          </div>
          {generated && <VerdictLine result={generated} />}
          {generated && <pre className="code-view invest-preview">{generated.code}</pre>}
        </div>

        <div className="invest-card">
          <h3>② 六角色投研决策</h3>
          <p className="form-hint">协调/行业/基本面/估值/交易风控/复盘进化,统一输出评分与风险提示。</p>
          <textarea className="code-input mono" rows={12} spellCheck={false}
            value={featuresText} onChange={(e) => setFeaturesText(e.target.value)} aria-label="标的特征 JSON" />
          <div className="invest-actions">
            <button type="button" className="btn btn-primary" disabled={busy === 'decide'} onClick={doDecide}>
              {busy === 'decide' ? '决策中…' : '开始决策'}
            </button>
          </div>
          {decision && (
            <div className="invest-result">
              <div className="metric-card">
                <div className="metric-label">最终建议</div>
                <div className="metric-value">{decision.recommendation} · 评分 {decision.final.score}</div>
              </div>
              {decision.needs_backtest && <div className="verify-banner verify-warn">角色存在分歧,建议回测仲裁后再执行。</div>}
              {Object.entries(decision.decisions).map(([key, d]) => (
                <div className="invest-role" key={key}>
                  <strong>{d.role}</strong> · {d.score}
                  <div className="form-hint">依据:{d.evidence.join(';') || '无'}</div>
                  {d.risks.length > 0 && <div className="form-hint">风险:{d.risks.join(';')}</div>}
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="invest-card">
          <h3>③ 因子 IC 检验与迭代</h3>
          <p className="form-hint">前瞻收益仅作评估标签;失效因子自动提出替代假设,不进入下单逻辑。</p>
          <textarea className="code-input mono" rows={10} spellCheck={false}
            value={obsText} onChange={(e) => setObsText(e.target.value)} aria-label="因子观测 JSON" />
          <div className="invest-actions">
            <button type="button" className="btn btn-primary" disabled={busy === 'iterate'} onClick={doIterate}>
              {busy === 'iterate' ? '检验中…' : '检验并迭代'}
            </button>
          </div>
          {iterate && (
            <div className="invest-result">
              {Object.entries(iterate.factor_reports || {}).map(([name, report]) => (
                <div className="invest-role" key={name}>
                  <strong>{name}</strong> · {report.status} · IC {report.ic} / IR {report.ir} / 胜率 {report.positive_rate}
                </div>
              ))}
              <div className="form-hint">
                保留:{iterate.promote.join('、') || '无'} · 淘汰:{iterate.reject.join('、') || '无'} ·
                观察:{iterate.observe.join('、') || '无'}
              </div>
            </div>
          )}
        </div>

        <div className="invest-card">
          <h3>④ 高手经验蒸馏</h3>
          <p className="form-hint">交割单反推偏好 + 文字规则提取 + 言行交叉验证,产出可复用配置。</p>
          <textarea className="code-input mono" rows={8} spellCheck={false}
            value={tradesText} onChange={(e) => setTradesText(e.target.value)} aria-label="交割单 JSON" />
          <input className="req-input" value={notes} onChange={(e) => setNotes(e.target.value)}
            placeholder="投资理念/复盘笔记,如:单票上限 10%,持有 30 天" aria-label="投资笔记" />
          <div className="invest-actions">
            <button type="button" className="btn btn-primary" disabled={busy === 'distill'} onClick={doDistill}>
              {busy === 'distill' ? '蒸馏中…' : '蒸馏'}
            </button>
          </div>
          {distilled && (
            <div className="invest-result">
              <div className="form-hint">交易 {distilled.trade_count} 笔 · 言行一致度 {distilled.validation.consistency}</div>
              {distilled.validation.inconsistencies.map((text, i) => (
                <div className="form-hint" key={i}>冲突:{text}</div>
              ))}
              <pre className="code-view invest-preview">{JSON.stringify(distilled.config, null, 2)}</pre>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}

import { useCallback, useEffect, useState } from 'react';
import { api } from '../api.js';

const PRESETS = [
  { key: 'openai', label: 'OpenAI', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini', auth_scheme: 'bearer' },
  { key: 'deepseek', label: 'DeepSeek', base_url: 'https://api.deepseek.com', model: 'deepseek-chat', auth_scheme: 'bearer' },
  { key: 'moonshot', label: 'Moonshot', base_url: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', auth_scheme: 'bearer' },
  { key: 'qwen', label: '通义千问', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', auth_scheme: 'bearer' },
  { key: 'zhipu', label: '智谱', base_url: 'https://open.bigmodel.cn/api/paas/v4', model: 'glm-4-flash', auth_scheme: 'bearer' },
  // 本地免鉴权端点:Base URL + 模型名即可启用,API Key 留空
  { key: 'ollama', label: 'Ollama 本地', base_url: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:7b', auth_scheme: 'bearer' },
  { key: 'custom', label: '自定义', base_url: '', model: '', auth_scheme: 'bearer' },
];

const EMPTY = {
  provider: 'custom', base_url: '', api_key: '', model: '',
  auth_scheme: 'bearer', timeout: 120, max_retries: 2, temperature: 0.2, extra_body: '',
};

// 当前生效配置的来源(后端 effective_source):网页设置文件 / 环境变量
const SOURCE_LABEL = { settings_file: '网页设置', env: '环境变量' };

// 额外请求体文本 → JSON 对象;留空 = 不设置(null)
function parseExtraBody(text) {
  const raw = String(text || '').trim();
  if (!raw) return null;
  const parsed = JSON.parse(raw);
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error('必须是 JSON 对象,如 {"thinking": {"type": "disabled"}}');
  }
  return parsed;
}

export default function SettingsPanel({ open, onClose, notify }) {
  const [form, setForm] = useState(EMPTY);
  const [current, setCurrent] = useState(null);
  const [showKey, setShowKey] = useState(false);
  const [clearKey, setClearKey] = useState(false); // 显式清除已保存的密钥(改用免鉴权端点)
  const [busy, setBusy] = useState('');

  // 数据源凭据(TUSHARE_TOKEN / FRED_API_KEY):与 LLM Key 同一套脱敏/0600 纪律
  const [dataForm, setDataForm] = useState({ tushare_token: '', fred_api_key: '' });
  const [dataCurrent, setDataCurrent] = useState(null);
  const [showDataKeys, setShowDataKeys] = useState(false);
  const [clearDataKeys, setClearDataKeys] = useState({ tushare_token: false, fred_api_key: false });

  const load = useCallback(async () => {
    try {
      const data = await api.llmSettings();
      setCurrent(data);
      setClearKey(false);
      setForm({
        provider: data.provider || 'custom',
        base_url: data.base_url || '',
        api_key: '',
        model: data.model || '',
        auth_scheme: data.auth_scheme || 'bearer',
        timeout: Number(data.timeout || 120),
        max_retries: Number(data.max_retries ?? 2),
        temperature: Number(data.temperature ?? 0.2),
        extra_body:
          data.extra_body && typeof data.extra_body === 'object'
            ? JSON.stringify(data.extra_body, null, 2)
            : '',
      });
    } catch (err) {
      notify('error', `读取 LLM 设置失败:${err.message}`);
    }
  }, [notify]);

  const loadDataCredentials = useCallback(async () => {
    try {
      const data = await api.dataCredentials();
      setDataCurrent(data);
      setDataForm({ tushare_token: '', fred_api_key: '' });
      setClearDataKeys({ tushare_token: false, fred_api_key: false });
    } catch (err) {
      notify('error', `读取数据源凭据失败:${err.message}`);
    }
  }, [notify]);

  useEffect(() => {
    if (open) { load(); loadDataCredentials(); }
  }, [open, load, loadDataCredentials]);

  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);

  const set = (key, value) => setForm((f) => ({ ...f, [key]: value }));

  const applyPreset = (preset) => {
    setForm((f) => ({
      ...f,
      provider: preset.key,
      base_url: preset.base_url || f.base_url,
      model: preset.model || f.model,
      auth_scheme: preset.auth_scheme,
    }));
  };

  // 请求体;额外请求体不是合法 JSON 对象时提示并返回 null(不发请求)
  const payload = () => {
    let extraBody = null;
    try {
      extraBody = parseExtraBody(form.extra_body);
    } catch (err) {
      notify('error', `额外请求体不是合法 JSON:${err.message}`);
      return null;
    }
    return {
      provider: form.provider,
      base_url: form.base_url.trim(),
      // 留空且未点"清除" → 省略(沿用已保存的密钥);点了"清除" → 空串(后端据此清除)
      api_key: clearKey ? '' : (form.api_key.trim() || undefined),
      model: form.model.trim(),
      auth_scheme: form.auth_scheme,
      timeout: Number(form.timeout),
      max_retries: Number(form.max_retries),
      temperature: Number(form.temperature),
      extra_body: extraBody,
    };
  };

  const onTest = async () => {
    const body = payload();
    if (!body) return;
    setBusy('test');
    try {
      const res = await api.testLlmSettings(body);
      if (!res.ok) {
        notify('warn', `连接失败:${res.detail}`);
      } else {
        const used = res.usage?.total_tokens ? `(${res.usage.total_tokens} tokens)` : '';
        notify('success', `连接成功:${res.reply}${res.keyless ? ' · 免鉴权' : ''} ${used}`);
      }
    } catch (err) {
      notify('error', `连接失败:${err.message}`);
    } finally { setBusy(''); }
  };

  const onSave = async () => {
    const body = payload();
    if (!body) return;
    setBusy('save');
    try {
      const res = await api.saveLlmSettings(body);
      setCurrent(res);
      setClearKey(false);
      setForm((f) => ({ ...f, api_key: '' }));
      notify('success', '大模型设置已保存,后续对话与优化立即生效。');
    } catch (err) {
      notify('error', `保存失败:${err.message}`);
    } finally { setBusy(''); }
  };

  const onReset = async () => {
    setBusy('reset');
    try {
      const res = await api.resetLlmSettings();
      setCurrent(res);
      setClearKey(false);
      setForm({ ...EMPTY });
      notify('success', '已恢复为内置确定性模型。');
    } catch (err) {
      notify('error', `重置失败:${err.message}`);
    } finally { setBusy(''); }
  };

  const setData = (key, value) => setDataForm((f) => ({ ...f, [key]: value }));

  const saveData = async () => {
    const body = {};
    for (const key of ['tushare_token', 'fred_api_key']) {
      body[key] = clearDataKeys[key] ? '' : (dataForm[key].trim() || undefined);
    }
    setBusy('save-data');
    try {
      const res = await api.saveDataCredentials(body);
      setDataCurrent(res);
      setDataForm({ tushare_token: '', fred_api_key: '' });
      setClearDataKeys({ tushare_token: false, fred_api_key: false });
      notify('success', '数据源凭据已保存,下次构建/回测自动生效,无需重启。');
    } catch (err) {
      notify('error', `保存数据源凭据失败:${err.message}`);
    } finally { setBusy(''); }
  };

  const resetData = async () => {
    if (!window.confirm('确认清除服务端保存的 Tushare Token 与 FRED API Key?\n\n进程环境变量中的凭据仍会继续生效。')) return;
    setBusy('reset-data');
    try {
      const res = await api.resetDataCredentials();
      setDataCurrent(res);
      setDataForm({ tushare_token: '', fred_api_key: '' });
      setClearDataKeys({ tushare_token: false, fred_api_key: false });
      notify('success', '已清除服务端保存的数据源凭据。');
    } catch (err) {
      notify('error', `清除失败:${err.message}`);
    } finally { setBusy(''); }
  };

  if (!open) return null;

  // 是否已启用真实大模型:后端按"网页设置优先、其次环境变量"的统一口径给出
  const enabled = Boolean(current?.effective_configured ?? current?.configured);
  const sourceLabel = SOURCE_LABEL[current?.effective_source] || '';
  const statusDetail = !enabled
    ? '配置 Base URL 与模型名后,用于策略生成、评审与 AI 优化(API Key 仅鉴权端点需要)'
    : current?.effective_source === 'env'
      ? '来自环境变量 AQUANT_LLM_BASE_URL / AQUANT_LLM_MODEL;在本页保存的设置优先于环境变量'
      : `${current?.provider && current.provider !== 'custom' ? `${current.provider} · ` : ''}${current?.model || ''}${
        current?.has_api_key ? ` · ${current.api_key_hint}` : ' · 免鉴权(未配置 API Key)'
      }`;

  return (
    <div className="settings-overlay" onMouseDown={onClose}>
      <aside className="settings-drawer" onMouseDown={(e) => e.stopPropagation()} aria-label="大模型 API 设置">
        <div className="settings-head">
          <div>
            <div className="settings-eyebrow">工作台配置</div>
            <h2>大模型 API 设置</h2>
          </div>
          <button className="icon-button" type="button" onClick={onClose} aria-label="关闭设置">×</button>
        </div>

        <div className={`settings-status ${enabled ? 'is-on' : ''}`}>
          <span className="settings-status-dot" />
          <div>
            <strong>
              {enabled ? `真实大模型已启用${sourceLabel ? ` · 来自${sourceLabel}` : ''}` : '当前使用内置确定性模型'}
            </strong>
            <div className="settings-status-sub">{statusDetail}</div>
          </div>
        </div>

        <div className="settings-section">
          <label className="settings-label">服务商预设</label>
          <div className="preset-grid">
            {PRESETS.map((p) => (
              <button
                key={p.key}
                type="button"
                className={`preset ${form.provider === p.key ? 'preset-active' : ''}`}
                onClick={() => applyPreset(p)}
              >
                {p.label}
              </button>
            ))}
          </div>
        </div>

        <div className="settings-form">
          <label className="settings-field">
            <span>Base URL</span>
            <input value={form.base_url} placeholder="https://api.example.com/v1" onChange={(e) => set('base_url', e.target.value)} />
          </label>
          <label className="settings-field">
            <span>模型名称</span>
            <input value={form.model} placeholder="gpt-4o-mini" onChange={(e) => set('model', e.target.value)} />
          </label>
          <label className="settings-field">
            <span>API Key(免鉴权端点可留空)</span>
            <div className="key-input">
              <input
                type={showKey ? 'text' : 'password'}
                value={form.api_key}
                disabled={clearKey}
                placeholder={
                  clearKey
                    ? '保存后清除已保存的密钥'
                    : current?.has_api_key
                      ? `已保存 ${current.api_key_hint}(留空则沿用)`
                      : '本地 Ollama / LM Studio / vLLM 等可留空'
                }
                onChange={(e) => { setClearKey(false); set('api_key', e.target.value); }}
                autoComplete="off"
              />
              <button type="button" className="key-toggle" onClick={() => setShowKey((v) => !v)}>
                {showKey ? '隐藏' : '显示'}
              </button>
              {current?.has_api_key && !clearKey && (
                <button
                  type="button"
                  className="key-toggle key-clear"
                  title="清除服务端已保存的密钥,改用免鉴权端点(保存设置后生效)"
                  onClick={() => { setClearKey(true); set('api_key', ''); }}
                >
                  清除
                </button>
              )}
              {clearKey && (
                <button type="button" className="key-toggle" onClick={() => setClearKey(false)}>
                  撤销
                </button>
              )}
            </div>
          </label>
          <div className="settings-row">
            <label className="settings-field">
              <span>认证方式</span>
              <select value={form.auth_scheme} onChange={(e) => set('auth_scheme', e.target.value)}>
                <option value="bearer">Bearer Token</option>
                <option value="api-key">api-key Header</option>
              </select>
            </label>
            <label className="settings-field">
              <span>超时（秒）</span>
              <input type="number" min="1" max="3600" value={form.timeout} onChange={(e) => set('timeout', e.target.value)} />
            </label>
          </div>
          <div className="settings-row">
            <label className="settings-field">
              <span>温度（temperature,0~2）</span>
              <input
                type="number" min="0" max="2" step="0.1" value={form.temperature}
                onChange={(e) => set('temperature', e.target.value)}
              />
            </label>
            <label className="settings-field">
              <span>失败重试次数（0~5）</span>
              <input
                type="number" min="0" max="5" value={form.max_retries}
                onChange={(e) => set('max_retries', e.target.value)}
              />
            </label>
          </div>
          <label className="settings-field">
            <span>
              额外请求体（JSON,可选）—— 原样并入请求体;值为 null 表示删除该默认参数,例如{' '}
              <code className="mono">{'{"temperature": null}'}</code>
            </span>
            <textarea
              className="settings-textarea mono" rows={3} spellCheck={false}
              value={form.extra_body} placeholder='{"thinking": {"type": "disabled"}}'
              onChange={(e) => set('extra_body', e.target.value)}
            />
          </label>
        </div>

        <div className="settings-section settings-data-section">
          <label className="settings-label">数据源凭据</label>
          <div className="settings-status-sub settings-data-status">
            Tushare:{dataCurrent?.has_tushare_token ? `已保存 ${dataCurrent.tushare_token_hint}` : '未保存'}
            {dataCurrent?.env_configured?.tushare_token ? ' · 环境变量已配置' : ''}
            <br />
            FRED:{dataCurrent?.has_fred_api_key ? `已保存 ${dataCurrent.fred_api_key_hint}` : '未保存'}
            {dataCurrent?.env_configured?.fred_api_key ? ' · 环境变量已配置' : ''}
          </div>
          <div className="settings-form">
            <label className="settings-field">
              <span>Tushare Token(Tushare Pro 必需)</span>
              <div className="key-input">
                <input
                  type={showDataKeys ? 'text' : 'password'}
                  value={dataForm.tushare_token}
                  disabled={clearDataKeys.tushare_token}
                  placeholder={clearDataKeys.tushare_token ? '保存后清除该凭据' : (dataCurrent?.has_tushare_token ? `已保存 ${dataCurrent.tushare_token_hint}(留空则沿用)` : '留空则不修改')}
                  onChange={(e) => { setClearDataKeys((c) => ({ ...c, tushare_token: false })); setData('tushare_token', e.target.value); }}
                  autoComplete="off"
                />
                {dataCurrent?.has_tushare_token && !clearDataKeys.tushare_token && (
                  <button type="button" className="key-toggle key-clear"
                    title="清除服务端已保存的 Tushare Token"
                    onClick={() => setClearDataKeys((c) => ({ ...c, tushare_token: true }))}>清除</button>
                )}
                {clearDataKeys.tushare_token && (
                  <button type="button" className="key-toggle"
                    onClick={() => setClearDataKeys((c) => ({ ...c, tushare_token: false }))}>撤销</button>
                )}
              </div>
            </label>
            <label className="settings-field">
              <span>FRED API Key(仅历史修订版本查询需要)</span>
              <div className="key-input">
                <input
                  type={showDataKeys ? 'text' : 'password'}
                  value={dataForm.fred_api_key}
                  disabled={clearDataKeys.fred_api_key}
                  placeholder={clearDataKeys.fred_api_key ? '保存后清除该凭据' : (dataCurrent?.has_fred_api_key ? `已保存 ${dataCurrent.fred_api_key_hint}(留空则沿用)` : '留空则不修改')}
                  onChange={(e) => { setClearDataKeys((c) => ({ ...c, fred_api_key: false })); setData('fred_api_key', e.target.value); }}
                  autoComplete="off"
                />
                {dataCurrent?.has_fred_api_key && !clearDataKeys.fred_api_key && (
                  <button type="button" className="key-toggle key-clear"
                    title="清除服务端已保存的 FRED API Key"
                    onClick={() => setClearDataKeys((c) => ({ ...c, fred_api_key: true }))}>清除</button>
                )}
                {clearDataKeys.fred_api_key && (
                  <button type="button" className="key-toggle"
                    onClick={() => setClearDataKeys((c) => ({ ...c, fred_api_key: false }))}>撤销</button>
                )}
              </div>
            </label>
            <button type="button" className="key-toggle settings-data-show" onClick={() => setShowDataKeys((v) => !v)}>
              {showDataKeys ? '隐藏凭据' : '显示输入'}
            </button>
          </div>
          <div className="settings-actions settings-data-actions">
            <button className="btn btn-danger-ghost" type="button" onClick={resetData} disabled={!!busy}>
              清除服务端凭据
            </button>
            <button className="btn btn-primary" type="button" onClick={saveData} disabled={!!busy}>
              {busy === 'save-data' ? '保存中…' : '保存数据源凭据'}
            </button>
          </div>
          <div className="settings-note">
            凭据仅保存在服务端本地文件(权限 0600),接口只返回脱敏提示;网页保存后下一次构建/回测自动生效。
            进程环境变量优先级低于网页设置;FRED 最新序列无需 Key,仅历史版本(vintage)查询需要。
          </div>
        </div>

        <div className="settings-note">
          Base URL 与模型名齐备即启用,API Key 仅鉴权端点需要(本地 Ollama / LM Studio / vLLM 可留空)。
          密钥仅保存在服务端本地文件（权限 0600）,接口不会回传明文。切换后立即生效,无需重启。
        </div>

        <div className="settings-actions">
          <button className="btn btn-ghost" type="button" onClick={onTest} disabled={!!busy}>
            {busy === 'test' ? '测试中…' : '测试连接'}
          </button>
          <button className="btn btn-danger-ghost" type="button" onClick={onReset} disabled={!!busy}>
            恢复默认
          </button>
          <button className="btn btn-primary" type="button" onClick={onSave} disabled={!!busy}>
            {busy === 'save' ? '保存中…' : '保存设置'}
          </button>
        </div>
      </aside>
    </div>
  );
}

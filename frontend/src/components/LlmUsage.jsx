// LLM 用量一行摘要:数据来自 /api/chat、/api/optimize、会话轮次响应的 llm_usage。
// calls = 逻辑调用次数(失败的调用也计);token 仅当上游返回 usage 时统计
// (tokens_reported=true),确定性兜底模型没有用量概念 → 只显示调用次数。
export default function LlmUsage({ usage, prefix = 'LLM 用量' }) {
  if (!usage || typeof usage !== 'object' || !usage.calls) return null;
  const fmt = (n) => Number(n || 0).toLocaleString('zh-CN');
  const tokens = usage.tokens_reported
    ? ` · ${fmt(usage.total_tokens)} tokens(输入 ${fmt(usage.prompt_tokens)} / 输出 ${fmt(usage.completion_tokens)})`
    : '';
  return <div className="llm-usage mono">{prefix}:{usage.calls} 次调用{tokens}</div>;
}

"""前端预置代码样例(frontend/src/samples.js)与 Layer 1 规则的一致性。

模板是用户和外部模型的起点代码:这里的断言保证模板不会随规则演进漂移成违规代码,
也让「明日开盘成交」这类带 WARNING 的合规写法在样例层面有回归保护。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from aquant.validation.ast_rules import check_ast
from aquant.validation.findings import RuleId, Severity

SAMPLES_JS = Path(__file__).resolve().parents[1] / "frontend" / "src" / "samples.js"


def _exported_code(name: str) -> str:
    text = SAMPLES_JS.read_text(encoding="utf-8")
    m = re.search(rf"export const {name} = `(.*?)`;", text, re.S)
    assert m, f"samples.js 中找不到导出 {name}"
    return m.group(1)


def _severities(code: str) -> tuple[list[RuleId], list[RuleId]]:
    findings = check_ast(code)
    return (
        sorted({f.rule for f in findings if f.severity is Severity.ERROR}),
        sorted({f.rule for f in findings if f.severity is Severity.WARNING}),
    )


@pytest.mark.parametrize("name", [
    "ARENA_SAMPLE_GOOD_CODE", "STUDIO_TEMPLATE_BLANK_CODE", "STUDIO_TEMPLATE_MA_CODE", "STUDIO_TEMPLATE_RSI_CODE",
])
def test_compliant_samples_pass_clean(name):
    assert _severities(_exported_code(name)) == ([], [])


def test_bad_sample_is_blocked():
    assert RuleId.AST_SHIFT_NEGATIVE in _severities(_exported_code("SAMPLE_BAD_CODE"))[0]


def test_next_open_sample_warns_but_passes():
    """次日开盘成交模板:合规写法(0 ERROR),只带一条「集合竞价不计滑点」的 WARNING。"""
    errors, warnings = _severities(_exported_code("STUDIO_TEMPLATE_NEXT_OPEN_CODE"))
    assert errors == []
    assert warnings == [RuleId.AST_OPEN_AUCTION_NO_SLIPPAGE]


def test_api_client_supports_lan_token():
    """局域网访问:URL ?token= 写入会话存储,所有请求带 X-Mcp-Token 头。"""
    text = (SAMPLES_JS.parent / "api.js").read_text(encoding="utf-8")
    assert "window.sessionStorage" in text
    assert "X-Mcp-Token" in text
    assert "searchParams.delete('token')" in text


def test_template_registry_lists_every_code_sample():
    text = SAMPLES_JS.read_text(encoding="utf-8")
    keys = re.findall(r"\{ key: '(\w+)', name: STUDIO_TEMPLATE_\w+_NAME, code: STUDIO_TEMPLATE_\w+_CODE \}", text)
    assert keys == ["ma", "rsi", "next_open", "blank"]

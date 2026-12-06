"""LLM API 设置:统一配置解析 + 本地持久化(密钥文件权限 0600,读取时脱敏)。

配置来源与优先级(``resolve_llm_config``,全平台唯一事实来源):

1. 网页设置页保存的本地文件(``AQUANT_LLM_SETTINGS_PATH``,默认
   ~/.aquant/llm_settings.json)—— 逐字段优先;
2. 环境变量 ``AQUANT_LLM_*`` —— 文件里该字段为空时回落;
3. 内置默认值。

启用真实 LLM 只需 Base URL 与模型名两项齐备;API Key 可留空(本地
Ollama / LM Studio / vLLM 等免鉴权端点)。两项缺一视为"配置不完整"并抛
``LLMConfigError``(避免半配置到运行期才暴露);两项都没有返回 None,
调用方走 DeterministicLLM 兜底。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ENV_SETTINGS_PATH = "AQUANT_LLM_SETTINGS_PATH"
DEFAULT_SETTINGS_PATH = Path.home() / ".aquant" / "llm_settings.json"

# 环境变量名(与 .env.example / README 对应)
ENV_BASE_URL = "AQUANT_LLM_BASE_URL"
ENV_API_KEY = "AQUANT_LLM_API_KEY"
ENV_MODEL = "AQUANT_LLM_MODEL"
ENV_AUTH_SCHEME = "AQUANT_LLM_AUTH_SCHEME"
ENV_TIMEOUT = "AQUANT_LLM_TIMEOUT"
ENV_TEMPERATURE = "AQUANT_LLM_TEMPERATURE"
ENV_EXTRA_BODY = "AQUANT_LLM_EXTRA_BODY"

AUTH_SCHEMES = ("bearer", "api-key")
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_TEMPERATURE = 0.2

MIN_TIMEOUT, MAX_TIMEOUT = 1.0, 3600.0
MIN_RETRIES, MAX_RETRIES = 0, 5
MIN_TEMPERATURE, MAX_TEMPERATURE = 0.0, 2.0

DEFAULTS: dict[str, Any] = {
    "provider": "custom",
    "base_url": "",
    "api_key": "",
    "model": "",
    "auth_scheme": "bearer",
    "timeout": DEFAULT_TIMEOUT,
    "max_retries": DEFAULT_MAX_RETRIES,
    "temperature": DEFAULT_TEMPERATURE,
    # 额外请求体(JSON 对象,原样并入 /chat/completions 请求体顶层;
    # 值为 null 表示从默认请求体里删除该键,如 {"temperature": null})
    "extra_body": None,
}


class LLMConfigError(ValueError):
    """LLM 配置不完整或取值非法(信息面向用户,可直接展示)。"""


@dataclass(frozen=True)
class LLMConfig:
    """一次解析完成的 LLM 配置(不可变;``OpenAICompatLLM.from_config`` 直接消费)。"""

    base_url: str
    model: str
    api_key: str = ""
    auth_scheme: str = "bearer"
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    temperature: float = DEFAULT_TEMPERATURE
    extra_body: dict[str, Any] | None = None

    @property
    def keyless(self) -> bool:
        """未配置 API Key(免鉴权端点):请求不附带认证头。"""
        return not self.api_key

    def __post_init__(self) -> None:
        # 无论从哪里构造(解析 / 设置页),统一去掉首尾空白与 Base URL 末尾的 "/"
        object.__setattr__(self, "base_url", str(self.base_url or "").strip().rstrip("/"))
        object.__setattr__(self, "model", str(self.model or "").strip())
        object.__setattr__(self, "api_key", str(self.api_key or "").strip())


# ---------------------------------------------------------------------------
# 读取与解析
# ---------------------------------------------------------------------------
def settings_path() -> Path:
    return Path(os.environ.get(ENV_SETTINGS_PATH) or DEFAULT_SETTINGS_PATH).expanduser()


def load_settings() -> dict[str, Any]:
    path = settings_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def parse_extra_body(raw: Any) -> dict[str, Any] | None:
    """额外请求体 → dict;空串 / None → None;字符串按 JSON 解析;其余必须是 JSON 对象(值可为 null)。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise LLMConfigError(f"LLM 额外请求体不是合法 JSON(AQUANT_LLM_EXTRA_BODY / extra_body):{exc}") from exc
    if not isinstance(data, dict):
        raise LLMConfigError("LLM 额外请求体必须是 JSON 对象,如 {\"thinking\": {\"type\": \"disabled\"}}")
    return dict(data)


def _float_in_range(name: str, label: str, raw: Any, default: float, low: float, high: float) -> float:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise LLMConfigError(f"LLM {label}({name})必须是数字,收到 {raw!r}") from exc
    if not low <= value <= high:
        raise LLMConfigError(f"LLM {label}({name})必须在 {low:g} ~ {high:g} 之间,收到 {value:g}")
    return value


def _int_in_range(name: str, label: str, raw: Any, default: int, low: int, high: int) -> int:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise LLMConfigError(f"LLM {label}({name})必须是整数,收到 {raw!r}") from exc
    if not low <= value <= high:
        raise LLMConfigError(f"LLM {label}({name})必须在 {low} ~ {high} 之间,收到 {value}")
    return value


def validate_config(config: LLMConfig) -> None:
    """校验一个已构造的配置(解析路径、设置页保存与测试连接共用同一套规则)。

    :raises LLMConfigError: Base URL / 模型名缺失,或认证方式、超时、重试次数、温度、
        额外请求体取值非法。
    """
    missing = [label for label, value in (("Base URL", config.base_url), ("模型名", config.model)) if not value]
    if missing:
        raise LLMConfigError(f"LLM 配置不完整:缺失 {'、'.join(missing)}。")
    if config.auth_scheme not in AUTH_SCHEMES:
        raise LLMConfigError(
            f"LLM 认证方式(auth_scheme)只能是 {' 或 '.join(AUTH_SCHEMES)},收到 {config.auth_scheme!r}"
        )
    if not MIN_TIMEOUT <= config.timeout <= MAX_TIMEOUT:
        raise LLMConfigError(f"LLM 超时(秒)必须在 {MIN_TIMEOUT:g} ~ {MAX_TIMEOUT:g} 之间,收到 {config.timeout:g}")
    if not MIN_RETRIES <= config.max_retries <= MAX_RETRIES:
        raise LLMConfigError(f"LLM 重试次数(max_retries)必须在 {MIN_RETRIES} ~ {MAX_RETRIES} 之间,收到 {config.max_retries}")
    if not MIN_TEMPERATURE <= config.temperature <= MAX_TEMPERATURE:
        raise LLMConfigError(
            f"LLM 温度(temperature)必须在 {MIN_TEMPERATURE:g} ~ {MAX_TEMPERATURE:g} 之间,收到 {config.temperature:g}"
        )
    if config.extra_body is not None and not isinstance(config.extra_body, dict):
        raise LLMConfigError("LLM 额外请求体(extra_body)必须是 JSON 对象,如 {\"thinking\": {\"type\": \"disabled\"}}")
    parse_extra_body(config.extra_body)


def resolve_llm_config() -> LLMConfig | None:
    """解析当前生效的 LLM 配置:设置文件逐字段优先,其次环境变量。

    :returns: 配置好的 ``LLMConfig``;Base URL 与模型名都未配置时返回 None(未启用);
    :raises LLMConfigError: 只配了其中一项,或 auth_scheme / timeout / temperature /
        extra_body 取值非法。
    """
    saved = load_settings()

    def pick(file_key: str, env_name: str) -> str:
        return str(saved.get(file_key) or os.environ.get(env_name) or "").strip()

    base_url = pick("base_url", ENV_BASE_URL)
    model = pick("model", ENV_MODEL)
    if not base_url and not model:
        if pick("api_key", ENV_API_KEY):
            raise LLMConfigError(
                f"LLM 配置不完整:已设置 {ENV_API_KEY},缺失 Base URL 与模型名。"
                "请在网页设置页补全,或设置 AQUANT_LLM_BASE_URL / AQUANT_LLM_MODEL。"
            )
        return None

    temperature_raw = saved.get("temperature")
    if temperature_raw is None:
        temperature_raw = os.environ.get(ENV_TEMPERATURE)
    extra_raw = saved.get("extra_body")
    if saved.get("extra_body") is None:  # 未保存(或显式置空)时回落环境变量
        extra_raw = os.environ.get(ENV_EXTRA_BODY)

    config = LLMConfig(
        base_url=base_url,
        model=model,
        api_key=pick("api_key", ENV_API_KEY),
        auth_scheme=(pick("auth_scheme", ENV_AUTH_SCHEME).lower() or "bearer"),
        timeout=_float_in_range(
            ENV_TIMEOUT, "超时(秒)", saved.get("timeout") or os.environ.get(ENV_TIMEOUT),
            DEFAULT_TIMEOUT, MIN_TIMEOUT, MAX_TIMEOUT,
        ),
        max_retries=_int_in_range(
            "max_retries", "重试次数", saved.get("max_retries"), DEFAULT_MAX_RETRIES, MIN_RETRIES, MAX_RETRIES,
        ),
        temperature=_float_in_range(
            ENV_TEMPERATURE, "温度(temperature)", temperature_raw,
            DEFAULT_TEMPERATURE, MIN_TEMPERATURE, MAX_TEMPERATURE,
        ),
        extra_body=parse_extra_body(extra_raw),
    )
    validate_config(config)
    return config


def llm_configured() -> bool:
    """是否已启用真实 LLM(解析失败按未配置处理,不向调用方抛异常)。"""
    try:
        return resolve_llm_config() is not None
    except LLMConfigError:
        return False


def effective_source() -> str | None:
    """当前 Base URL 来自哪里:'settings_file'(网页设置)/ 'env'(环境变量)/ None(未配置)。"""
    if str(load_settings().get("base_url") or "").strip():
        return "settings_file"
    if str(os.environ.get(ENV_BASE_URL) or "").strip():
        return "env"
    return None


# ---------------------------------------------------------------------------
# 写入与展示
# ---------------------------------------------------------------------------
def save_settings(data: dict[str, Any]) -> dict[str, Any]:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**DEFAULTS, **{k: v for k, v in data.items() if k in DEFAULTS}}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return payload


def clear_settings() -> None:
    path = settings_path()
    if path.exists():
        path.unlink()


def redact(data: dict[str, Any]) -> dict[str, Any]:
    """对外展示用:永不回传明文密钥,只给是否已保存与首尾提示。"""
    key = str(data.get("api_key") or "")
    out = {k: data.get(k, DEFAULTS.get(k)) for k in DEFAULTS}
    out.pop("api_key", None)
    out["has_api_key"] = bool(key)
    out["api_key_hint"] = f"{key[:4]}••••{key[-4:]}" if len(key) > 8 else ("••••" if key else "")
    out["configured"] = all(str(out.get(k) or "").strip() for k in ("base_url", "model"))
    out["keyless"] = out["configured"] and not key
    out["settings_path"] = str(settings_path())
    return out

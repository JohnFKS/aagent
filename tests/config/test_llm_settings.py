"""统一 LLM 配置解析测试(aquant.config.llm_settings):优先级、免鉴权端点、取值校验、持久化与脱敏。

全部离线:设置文件指向 tmp_path,环境变量用 monkeypatch 隔离。
"""

from __future__ import annotations

import json
import os

import pytest

from aquant.config import llm_settings as mod

_ENV_NAMES = (
    "AQUANT_LLM_BASE_URL", "AQUANT_LLM_API_KEY", "AQUANT_LLM_MODEL", "AQUANT_LLM_AUTH_SCHEME",
    "AQUANT_LLM_TIMEOUT", "AQUANT_LLM_TEMPERATURE", "AQUANT_LLM_EXTRA_BODY",
)
_ALL_ENV = ("AQUANT_LLM_BASE_URL", "AQUANT_LLM_API_KEY", "AQUANT_LLM_MODEL")


@pytest.fixture()
def clean(monkeypatch, tmp_path):
    """清空全部 LLM 环境变量,设置文件指向临时目录。"""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AQUANT_LLM_SETTINGS_PATH", str(tmp_path / "llm_settings.json"))
    return tmp_path


def _env(monkeypatch, **values: str) -> None:
    names = {
        "base_url": mod.ENV_BASE_URL, "api_key": mod.ENV_API_KEY, "model": mod.ENV_MODEL,
        "auth_scheme": mod.ENV_AUTH_SCHEME, "timeout": mod.ENV_TIMEOUT,
        "temperature": mod.ENV_TEMPERATURE, "extra_body": mod.ENV_EXTRA_BODY,
    }
    for key, value in values.items():
        monkeypatch.setenv(names[key], value)


class TestResolve:
    def test_unconfigured_returns_none(self, clean, monkeypatch):
        assert mod.resolve_llm_config() is None
        assert mod.llm_configured() is False
        assert mod.effective_source() is None

    def test_env_with_key(self, clean, monkeypatch):
        _env(monkeypatch, base_url="http://llm.example/v1/", api_key="sk-abc", model="m1")
        cfg = mod.resolve_llm_config()
        assert (cfg.base_url, cfg.api_key, cfg.model) == ("http://llm.example/v1", "sk-abc", "m1")
        assert cfg.auth_scheme == "bearer" and cfg.timeout == 120.0 and cfg.max_retries == 2
        assert cfg.temperature == 0.2 and cfg.extra_body is None
        assert cfg.keyless is False
        assert mod.llm_configured() is True
        assert mod.effective_source() == "env"

    def test_keyless_endpoint_needs_no_api_key(self, clean, monkeypatch):
        """本地 Ollama / LM Studio / vLLM 等免鉴权端点:Base URL + 模型名即可启用。"""
        _env(monkeypatch, base_url="http://127.0.0.1:11434/v1", model="qwen2.5:7b")
        cfg = mod.resolve_llm_config()
        assert cfg.keyless is True and cfg.api_key == ""
        assert mod.llm_configured() is True

    def test_only_api_key_is_incomplete(self, clean, monkeypatch):
        _env(monkeypatch, api_key="sk-orphan")
        with pytest.raises(mod.LLMConfigError, match="配置不完整"):
            mod.resolve_llm_config()
        assert mod.llm_configured() is False  # 配置非法按未启用处理,不抛

    def test_half_configured_reports_missing_field(self, clean, monkeypatch):
        _env(monkeypatch, base_url="http://llm.example/v1")
        with pytest.raises(mod.LLMConfigError, match="缺失 模型名"):
            mod.resolve_llm_config()
        _env(monkeypatch, model="m1")
        monkeypatch.delenv(mod.ENV_BASE_URL)
        with pytest.raises(mod.LLMConfigError, match="缺失 Base URL"):
            mod.resolve_llm_config()

    def test_settings_file_wins_per_field_env_fills_gaps(self, clean, monkeypatch):
        """网页设置逐字段优先;文件里留空的字段回落环境变量。"""
        mod.save_settings({"base_url": "http://from-file/v1", "model": "file-model", "api_key": ""})
        _env(monkeypatch, base_url="http://from-env/v1", api_key="sk-from-env", model="env-model")
        cfg = mod.resolve_llm_config()
        assert cfg.base_url == "http://from-file/v1" and cfg.model == "file-model"
        assert cfg.api_key == "sk-from-env"  # 文件未保存密钥 → 用环境变量里的
        assert mod.effective_source() == "settings_file"

    def test_tunables_from_file_then_env_then_default(self, clean, monkeypatch):
        _env(monkeypatch, base_url="http://llm.example/v1", model="m1", timeout="300",
             temperature="0.7", extra_body='{"thinking": {"type": "disabled"}}')
        cfg = mod.resolve_llm_config()
        assert (cfg.timeout, cfg.temperature) == (300.0, 0.7)
        assert cfg.extra_body == {"thinking": {"type": "disabled"}}
        # 文件里的值优先于环境变量
        mod.save_settings({"base_url": "http://llm.example/v1", "model": "m1", "timeout": 45, "temperature": 0.1})
        cfg = mod.resolve_llm_config()
        assert (cfg.timeout, cfg.temperature) == (45.0, 0.1)
        assert cfg.extra_body == {"thinking": {"type": "disabled"}}  # 文件未设置 → 仍取环境变量
        # 文件显式保存空对象 → 不再回落环境变量
        mod.save_settings({"base_url": "http://llm.example/v1", "model": "m1", "extra_body": {}})
        assert mod.resolve_llm_config().extra_body == {}

    def test_extra_body_null_values_are_kept_for_deletion(self, clean, monkeypatch):
        _env(monkeypatch, base_url="u", model="m", extra_body='{"temperature": null, "top_k": 1}')
        assert mod.resolve_llm_config().extra_body == {"temperature": None, "top_k": 1}

    @pytest.mark.parametrize(
        "env_name, value, message",
        [
            ("AQUANT_LLM_AUTH_SCHEME", "basic", "认证方式"),
            ("AQUANT_LLM_TIMEOUT", "0", "超时"),
            ("AQUANT_LLM_TIMEOUT", "abc", "超时"),
            ("AQUANT_LLM_TEMPERATURE", "2.5", "温度"),
            ("AQUANT_LLM_EXTRA_BODY", "{not json", "合法 JSON"),
            ("AQUANT_LLM_EXTRA_BODY", "[1, 2]", "JSON 对象"),
        ],
    )
    def test_invalid_values_raise_config_error(self, clean, monkeypatch, env_name, value, message):
        _env(monkeypatch, base_url="http://llm.example/v1", model="m1")
        monkeypatch.setenv(env_name, value)
        with pytest.raises(mod.LLMConfigError, match=message):
            mod.resolve_llm_config()
        assert mod.llm_configured() is False

    def test_invalid_saved_values_raise_config_error(self, clean):
        mod.save_settings({"base_url": "http://llm.example/v1", "model": "m1", "max_retries": 99})
        with pytest.raises(mod.LLMConfigError, match="重试次数"):
            mod.resolve_llm_config()

    def test_config_error_is_value_error(self, clean):
        """LLMConfigError 是 ValueError 子类:旧的 except ValueError 行为保持兼容。"""
        assert issubclass(mod.LLMConfigError, ValueError)


class TestValidateConfig:
    def test_accepts_keyless_and_rejects_bad_values(self, clean):
        mod.validate_config(mod.LLMConfig(base_url="http://x/v1", model="m"))  # 不抛
        with pytest.raises(mod.LLMConfigError, match="缺失 Base URL"):
            mod.validate_config(mod.LLMConfig(base_url="", model="m"))
        with pytest.raises(mod.LLMConfigError, match="温度"):
            mod.validate_config(mod.LLMConfig(base_url="http://x", model="m", temperature=3.0))
        with pytest.raises(mod.LLMConfigError, match="JSON 对象"):
            mod.validate_config(mod.LLMConfig(base_url="http://x", model="m", extra_body="not-a-dict"))  # type: ignore[arg-type]


class TestPersistence:
    def test_save_writes_new_fields_with_owner_only_permissions(self, clean):
        saved = mod.save_settings({
            "base_url": "http://llm.example/v1", "model": "m1", "temperature": 0.5,
            "extra_body": {"top_p": 0.9}, "unrelated": "dropped",
        })
        assert saved["temperature"] == 0.5 and saved["extra_body"] == {"top_p": 0.9}
        assert "unrelated" not in saved
        raw = json.loads(mod.settings_path().read_text(encoding="utf-8"))
        assert raw["model"] == "m1"
        if os.name == "posix":
            assert oct(mod.settings_path().stat().st_mode & 0o777) == "0o600"

    def test_redact_never_returns_key_and_reports_keyless(self, clean):
        assert "api_key" not in mod.redact({"api_key": "sk-secret-123456", "base_url": "u", "model": "m"})
        out = mod.redact({"api_key": "sk-secret-123456", "base_url": "u", "model": "m"})
        assert out["has_api_key"] is True and out["keyless"] is False and out["configured"] is True
        assert out["api_key_hint"] == "sk-s••••3456"
        keyless = mod.redact({"base_url": "u", "model": "m"})
        assert keyless["has_api_key"] is False and keyless["keyless"] is True
        assert keyless["configured"] is True  # 启用不再要求必须有密钥
        assert mod.redact({})["configured"] is False

    def test_clear_settings(self, clean):
        mod.save_settings({"base_url": "u", "model": "m"})
        mod.clear_settings()
        assert not mod.settings_path().exists()
        assert mod.load_settings() == {}

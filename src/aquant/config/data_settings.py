"""数据源凭据的网页设置:本地 0600 文件保存,接口只回脱敏值。

与 ``llm_settings.py`` 同一套纪律:
- 文件默认 ``~/.aquant/data_settings.json``,``AQUANT_DATA_SETTINGS_PATH`` 可覆盖;
- 原子写 + 权限 0600,密钥绝不进源码/日志/Git;
- 读取时逐字段优先网页设置,其次进程环境变量(``TUSHARE_TOKEN`` / ``FRED_API_KEY``);
- ``redact()`` 永不返回明文,只给 ``has_*`` 与首尾各 4 字符的掩码。

凭据在 ``sources.make_source()`` 构造时按名字注入,因此网页保存后下一次构建/回测
立即生效,不需要重启服务;已构造好的源实例仍沿用其构造时的值。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ENV_SETTINGS_PATH = "AQUANT_DATA_SETTINGS_PATH"
DEFAULT_SETTINGS_PATH = Path.home() / ".aquant" / "data_settings.json"

# 字段 → 进程环境变量名。.env 加载器也把这两个名字列入白名单(见 envfile.py)。
ENV_NAMES: dict[str, str] = {
    "tushare_token": "TUSHARE_TOKEN",
    "fred_api_key": "FRED_API_KEY",
}
DEFAULTS: dict[str, str] = {"tushare_token": "", "fred_api_key": ""}


def settings_path() -> Path:
    """凭据文件路径(每次读取,便于测试隔离 HOME)。"""
    env = os.environ.get(ENV_SETTINGS_PATH)
    return Path(env) if env else DEFAULT_SETTINGS_PATH


def load_settings() -> dict[str, str]:
    """读取已保存的凭据;文件缺失/损坏时按空配置处理(不抛异常阻断启动)。"""
    path = settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return dict(DEFAULTS)
    if not isinstance(data, dict):
        return dict(DEFAULTS)
    return {key: str(data.get(key) or "").strip() for key in DEFAULTS}


def save_settings(data: dict[str, Any]) -> dict[str, str]:
    """合并已知字段并原子写入(权限 0600);未知字段丢弃。"""
    merged = dict(DEFAULTS)
    for key in DEFAULTS:
        value = data.get(key)
        if value is not None:
            merged[key] = str(value).strip()
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return merged


def clear_settings() -> None:
    """删除本地凭据文件(进程环境变量仍可继续提供凭据)。"""
    try:
        settings_path().unlink()
    except FileNotFoundError:
        pass


def _hint(value: str) -> str:
    value = str(value or "")
    if len(value) <= 8:
        return "••••" if value else ""
    return f"{value[:4]}••••{value[-4:]}"


def redact(data: dict[str, Any]) -> dict[str, Any]:
    """返回可安全给前端的视图:无明文,只有 has_*/hint 与生效来源。"""
    out: dict[str, Any] = dict(DEFAULTS)
    for key in DEFAULTS:
        value = str(data.get(key) or "")
        out[key] = ""
        out[f"has_{key}"] = bool(value)
        out[f"{key}_hint"] = _hint(value)
    out["settings_path"] = str(settings_path())
    out["env_configured"] = {
        key: bool(os.environ.get(env_name, "").strip())
        for key, env_name in ENV_NAMES.items()
    }
    return out


@dataclass(frozen=True)
class DataCredentials:
    """当前生效的数据源凭据(网页设置逐字段优先,其次环境变量)。"""

    tushare_token: str = ""
    fred_api_key: str = ""

    @property
    def has_tushare_token(self) -> bool:
        return bool(self.tushare_token)

    @property
    def has_fred_api_key(self) -> bool:
        return bool(self.fred_api_key)


def resolve_credentials() -> DataCredentials:
    """统一解析入口:网页保存的值 > 进程环境变量 > 空。"""
    saved = load_settings()
    values: dict[str, str] = {}
    for key, env_name in ENV_NAMES.items():
        values[key] = saved.get(key) or os.environ.get(env_name, "").strip() or ""
    return DataCredentials(
        tushare_token=values["tushare_token"], fred_api_key=values["fred_api_key"]
    )

"""主力 + 备用源:单方法级故障切换(不到十行的核心逻辑)。

免费源会宕机、限流、突然改接口。跨源比价(``cross_check``)解决"选谁做整段主力",
本模块解决"主力在半路挂了怎么办":每个协议方法先走主力,抛异常就切备用并记录
warnings;返回结构不为 "空" 才算成功(空表/空集合视为正常结果,不误切)。

口径纪律:备用源必须实现同一 BarSource 协议(真实价 + 单独 hfq 因子)。
切换发生在单次调用上,跨源比价不通过的组合不应启用 fallback。
"""

from __future__ import annotations

from typing import Any

__all__ = ["ResilientSource"]


class ResilientSource:
    """把两个 BarSource 包成一个:主方法失败即切备用,失败事件记入 ``warnings``。"""

    def __init__(self, primary: Any, backup: Any, *, name: str = "primary") -> None:
        self.primary = primary
        self.backup = backup
        self.name = name
        self.warnings: list[str] = []

    def _call(self, method: str, *args: Any) -> Any:
        try:
            return getattr(self.primary, method)(*args)
        except Exception as exc:  # noqa: BLE001 - 任何源异常都触发降级
            self.warnings.append(
                f"{self.name}.{method} 失败,切换备用:{type(exc).__name__}: {exc}"
            )
            return getattr(self.backup, method)(*args)

    def instruments(self) -> list[dict]:
        return self._call("instruments")

    def daily_raw(self, oid: str):
        return self._call("daily_raw", oid)

    def adjust_factor(self, oid: str):
        return self._call("adjust_factor", oid)

    def dividends(self, oid: str):
        return self._call("dividends", oid)

    def splits(self, oid: str):
        return self._call("splits", oid)

    def suspended_days(self, oid: str) -> list[int]:
        return self._call("suspended_days", oid)

    def st_days(self, oid: str) -> list[int]:
        return self._call("st_days", oid)

    def close(self) -> None:
        for source in (self.primary, self.backup):
            close = getattr(source, "close", None)
            if callable(close):
                close()

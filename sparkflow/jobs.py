"""后台任务管理。

登录、刷新好友、发送都要开浏览器，同一时间只准跑一个，
不然两个 Chromium 抢同一个 profile 目录会打架。
网页上的按钮只负责「启动」，然后靠轮询看状态和日志。
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from . import logbus, store

_state: dict[str, Any] = {
    "name": "",
    "state": "idle",  # idle / running / done / error
    "detail": "",
    "startedAt": "",
    "finishedAt": "",
}
_task: asyncio.Task | None = None


class Busy(RuntimeError):
    """已经有任务在跑了。"""


def is_busy() -> bool:
    return _task is not None and not _task.done()


def snapshot() -> dict[str, Any]:
    return dict(_state, busy=is_busy())


def start(name: str, factory: Callable[[], Awaitable[Any]]) -> None:
    global _task
    if is_busy():
        raise Busy(f"「{_state['name']}」还在跑，等它结束再操作")

    _state.update(
        name=name,
        state="running",
        detail="",
        startedAt=store.now_local().isoformat(timespec="seconds"),
        finishedAt="",
    )
    logbus.log(f"▶ 开始：{name}")
    _task = asyncio.create_task(_run(name, factory))


async def _run(name: str, factory: Callable[[], Awaitable[Any]]) -> None:
    try:
        summary = await factory()
    except Exception as exc:  # 任何失败都记下来给网页看，不让它悄悄消失
        _state.update(
            state="error",
            detail=str(exc),
            finishedAt=store.now_local().isoformat(timespec="seconds"),
        )
        logbus.error(f"✖ {name} 失败：{exc}")
        return

    # 任务函数可以返回一句话当结论。没返回就写「完成」。
    # 「跑完了」和「干成了」是两回事 —— 比如一轮发送可能一个都没发出去，
    # 这时候网页上不该只显示一个绿勾。
    _state.update(
        state="done",
        detail=str(summary) if summary else "完成",
        finishedAt=store.now_local().isoformat(timespec="seconds"),
    )
    logbus.log(f"✔ 完成：{name}")

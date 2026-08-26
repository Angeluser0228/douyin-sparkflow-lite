"""内存里的日志缓冲区。

网页靠轮询 /api/logs 把新日志取走显示，所以这里要记住最近的若干条，
并给每条一个自增序号，网页只要说「我看到第 N 条了」就能拿到后面的。
同时追加写一份到 logs/app.log，方便事后翻查。
"""
from __future__ import annotations

import threading
from collections import deque
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_FILE = ROOT / "logs" / "app.log"
MAX_LINES = 800

_lock = threading.Lock()
_lines: deque[dict] = deque(maxlen=MAX_LINES)
_seq = 0


def log(message: object, level: str = "info") -> None:
    """记一条日志。level 用 info / warn / error，网页会按颜色区分。"""
    global _seq

    text = str(message)
    stamp = datetime.now().strftime("%H:%M:%S")
    with _lock:
        _seq += 1
        _lines.append({"seq": _seq, "time": stamp, "level": level, "text": text})

    print(f"[{stamp}] {text}", flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now().isoformat(timespec='seconds')} [{level}] {text}\n")
    except OSError:
        # 写文件失败不该影响主流程
        pass


def warn(message: object) -> None:
    log(message, level="warn")


def error(message: object) -> None:
    log(message, level="error")


def since(seq: int) -> list[dict]:
    """取出序号大于 seq 的日志。"""
    with _lock:
        return [entry for entry in _lines if entry["seq"] > seq]


def latest_seq() -> int:
    with _lock:
        return _seq

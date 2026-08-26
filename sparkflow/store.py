"""配置和账号数据的读写。

所有数据都是 JSON 明文文件，你随时可以打开看、手工改：
  config.json               设置：消息模板、发送时间窗口等
  accounts.json             抖音账号（含 cookie）、好友名单、发送历史
  state/profiles/<账号ID>/  Chromium 的登录态目录，登录一次就留在这

accounts.json 里有 cookie，等于你的登录凭证，别发给别人、别提交到 git。
"""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
ACCOUNTS_PATH = ROOT / "accounts.json"
PROFILE_ROOT = ROOT / "state" / "profiles"

TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_CONFIG: dict[str, Any] = {
    # 发给好友的内容。留空且没开一言时会拒绝发送。
    "messageTemplate": "✨今日火花+1",
    # 开启后每条消息用「一言」API 随机取一句话，模板会被忽略
    "useHitokoto": False,
    "hitokotoTypes": ["诗词"],
    # 只在这个时间段内发（定时任务用；网页上点「立即发送」不受限制）
    "sendWindow": {"startHour": 10, "endHour": 18},
    # 打字速度，每个字之间停多少毫秒。太快像机器人，太慢浪费时间。
    "typeDelayMs": 60,
    # 两个好友之间随机等待的秒数区间
    "minIntervalSeconds": 20,
    "maxIntervalSeconds": 60,
    # 开着的话每次跑任务都在浏览器窗口里做（能看见过程，方便排错）
    "showBrowser": False,
    # 发送走哪条路：
    #   webchat = 抖音网页版私信页，按名字在最近会话列表里直接点开（推荐，不用滚列表）
    #   creator = 创作者中心「朋友私信」，靠滚好友列表找人（老路子，网页版打不开时兜底）
    "sendChannel": "webchat",
}


def now_local() -> datetime:
    return datetime.now(TZ)


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_config() -> dict[str, Any]:
    """读设置。缺的键用默认值补上，所以升级后老配置也能用。"""
    stored = _read_json(CONFIG_PATH, {})
    config = dict(DEFAULT_CONFIG)
    if isinstance(stored, dict):
        config.update(stored)
    window = dict(DEFAULT_CONFIG["sendWindow"])
    if isinstance(stored, dict) and isinstance(stored.get("sendWindow"), dict):
        window.update(stored["sendWindow"])
    config["sendWindow"] = window
    return config


def save_config(changes: dict[str, Any]) -> dict[str, Any]:
    config = load_config()
    config.update(changes)
    _write_json(CONFIG_PATH, config)
    return config


def load_accounts() -> list[dict[str, Any]]:
    data = _read_json(ACCOUNTS_PATH, [])
    return data if isinstance(data, list) else []


def save_accounts(accounts: list[dict[str, Any]]) -> None:
    _write_json(ACCOUNTS_PATH, accounts)


def find_account(ref: str) -> dict[str, Any] | None:
    for account in load_accounts():
        if account.get("ref") == ref:
            return account
    return None


def profile_dir(ref: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(ref))
    return PROFILE_ROOT / (safe or "unknown")


def upsert_account(ref: str, name: str, cookies: list[dict]) -> dict[str, Any]:
    """登录成功后写入账号。已存在就只更新 cookie 和登录时间，保留好友名单。"""
    accounts = load_accounts()
    for account in accounts:
        if account.get("ref") == ref:
            account["name"] = name or account.get("name") or ref
            account["cookies"] = cookies
            account["loginAt"] = now_local().isoformat(timespec="seconds")
            save_accounts(accounts)
            return account

    account = {
        "ref": ref,
        "name": name or ref,
        "enabled": True,
        "cookies": cookies,
        "friends": [],
        "friendsUpdatedAt": "",
        "targets": [],
        "history": {},
        "loginAt": now_local().isoformat(timespec="seconds"),
    }
    accounts.append(account)
    save_accounts(accounts)
    return account


def update_account(ref: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    accounts = load_accounts()
    for account in accounts:
        if account.get("ref") == ref:
            account.update(changes)
            save_accounts(accounts)
            return account
    return None


def delete_account(ref: str) -> bool:
    accounts = load_accounts()
    remaining = [account for account in accounts if account.get("ref") != ref]
    if len(remaining) == len(accounts):
        return False
    save_accounts(remaining)
    shutil.rmtree(profile_dir(ref), ignore_errors=True)
    return True


def mark_pending(ref: str, target: str, message: str) -> None:
    """按下发送键之前先记一条「结果未知」。

    确认那一步可能超时、程序也可能被中断，这时候消息其实很有可能已经发出去了。
    先占位，今天就不会再给这个人发第二条 —— 宁可漏发也别重复发。
    确认出结果后 record_send 会把这条覆盖掉。
    """
    accounts = load_accounts()
    for account in accounts:
        if account.get("ref") != ref:
            continue
        history = account.setdefault("history", {})
        history[target] = {
            "message": message,
            "ok": False,
            "status": "unknown",
            "detail": "已按下发送，还没确认结果",
            "sentAt": now_local().isoformat(timespec="seconds"),
            "sentDate": today_str(),
        }
        save_accounts(accounts)
        return


def record_send(ref: str, target: str, message: str, ok: bool, detail: str) -> None:
    """记一次发送结果，用来判断今天发过没有。"""
    accounts = load_accounts()
    for account in accounts:
        if account.get("ref") != ref:
            continue
        history = account.setdefault("history", {})
        history[target] = {
            "message": message,
            "ok": bool(ok),
            "status": "success" if ok else "failed",
            "detail": detail,
            "sentAt": now_local().isoformat(timespec="seconds"),
            # 失败就把日期清掉，这样今天还能再试；成功和「结果未知」都占住今天
            "sentDate": today_str() if ok else "",
        }
        save_accounts(accounts)
        return


def sent_today(account: dict[str, Any], target: str) -> bool:
    """今天还要不要给这个人发。成功、以及结果未知，都算「今天别再发了」。"""
    entry = (account.get("history") or {}).get(target) or {}
    if entry.get("sentDate") != today_str():
        return False
    return bool(entry.get("ok")) or entry.get("status") == "unknown"


def pending_today(account: dict[str, Any], target: str) -> bool:
    """今天按了发送但没确认出结果的。网页上单独标一下，别跟「已发」混在一起。"""
    entry = (account.get("history") or {}).get(target) or {}
    return entry.get("sentDate") == today_str() and entry.get("status") == "unknown"


def last_message_to(account: dict[str, Any], target: str) -> str:
    entry = (account.get("history") or {}).get(target) or {}
    return str(entry.get("message") or "")


def in_send_window(config: dict[str, Any] | None = None) -> bool:
    config = config or load_config()
    window = config.get("sendWindow") or {}
    hour = now_local().hour
    start = int(window.get("startHour", 10))
    end = int(window.get("endHour", 18))
    return start <= hour <= end

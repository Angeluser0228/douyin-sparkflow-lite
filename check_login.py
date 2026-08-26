"""只测登录，不发任何消息。

排错用：最担心的两件事是「保存的 cookie 还认不认」和「抖音会不会弹安全验证」。
这个脚本把私信页打开、把最近会话列表读一遍就结束，一条消息都不会发出去，所以随便跑。

用法：
    python check_login.py
"""
from __future__ import annotations

import asyncio
import sys

from sparkflow import douyin, logbus, store


async def main() -> int:
    accounts = [
        account for account in store.load_accounts() if account.get("enabled", True)
    ]
    if not accounts:
        logbus.error("没有账号：accounts.json 是空的，先在控制台扫码登录一个")
        return 1

    failures = 0
    for account in accounts:
        name = account.get("name") or account.get("ref")
        logbus.log(f"检查账号「{name}」…")
        try:
            await douyin.check_login(account)
        except Exception as exc:
            logbus.error(f"账号「{name}」检查不通过：{exc}")
            failures += 1
    if not failures:
        logbus.log("登录检查通过，可以放心让它到点自己发")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

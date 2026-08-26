"""命令行跑一轮发送，给以后的定时任务用（网页上点按钮走的是同一套代码）。

用法：
    python run_once.py           只发今天还没发成功的，且只在设置的时段内发
    python run_once.py --force   忽略时段限制，勾选的好友全部重发一遍
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from sparkflow import douyin, logbus, store


async def main(force: bool) -> int:
    config = store.load_config()

    if not force and not store.in_send_window(config):
        window = config["sendWindow"]
        start = window["startHour"]
        end = window["endHour"]
        logbus.log(f"现在不在发送时段（{start}:00 - {end}:59），什么都不做")
        return 0

    accounts = [
        account
        for account in store.load_accounts()
        if account.get("enabled", True) and account.get("targets")
    ]
    if not accounts:
        logbus.error("没有可用账号：先启动网页控制台，扫码登录并勾选要维护的好友")
        return 1

    failures = 0
    for account in accounts:
        try:
            result = await douyin.send_round(account, only_unsent=not force)
            failures += len(result["failed"])
        except Exception as exc:
            logbus.error(f"账号「{account.get('name')}」这一轮出错：{exc}")
            failures += 1

    return 1 if failures else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="跑一轮火花维护发送")
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略发送时段，今天已经发成功的也重发",
    )
    sys.exit(asyncio.run(main(parser.parse_args().force)))

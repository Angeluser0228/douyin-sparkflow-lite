"""决定这一条消息发什么内容。

两种来源：
  1. 自己写的固定模板（config.json 的 messageTemplate）
  2. 一言 API 随机取一句话（useHitokoto 打开时）

另外做一件小事：如果这次要发的内容和上次发给这个人的一模一样，
就在结尾加一个随机表情错开一下——连续发一样的字更容易被当成机器。
"""
from __future__ import annotations

import random

import requests

HITOKOTO_API = "https://v1.hitokoto.cn/"

# 一言的分类代号
HITOKOTO_TYPES = {
    "动画": "a",
    "漫画": "b",
    "游戏": "c",
    "文学": "d",
    "原创": "e",
    "来自网络": "f",
    "其他": "g",
    "影视": "h",
    "诗词": "i",
    "哲学": "k",
    "抖机灵": "l",
}

VARIANT_SUFFIXES = ["✨", "🔥", "🌟", "☀️", "🌈", "💫"]


def fetch_hitokoto(types: list[str] | None = None) -> str:
    """取一句一言。失败返回空字符串，让调用方回退到模板。"""
    params = []
    for label in types or []:
        code = HITOKOTO_TYPES.get(label)
        if code:
            params.append(("c", code))

    try:
        response = requests.get(HITOKOTO_API, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        return ""

    sentence = str(data.get("hitokoto") or "").strip()
    if not sentence:
        return ""
    source = str(data.get("from") or "").strip()
    return f"{sentence} —— {source}" if source else sentence


def build_message(config: dict, previous_message: str = "") -> str:
    """生成要发送的文本。拿不到任何内容时抛错，避免发出一条空消息。"""
    template = str(config.get("messageTemplate") or "").strip()
    message = ""

    if config.get("useHitokoto"):
        message = fetch_hitokoto(config.get("hitokotoTypes") or [])

    if not message:
        message = template

    if not message:
        raise ValueError("消息内容是空的：请在设置里填写消息模板，或打开一言")

    if previous_message and message.strip() == previous_message.strip():
        message = f"{message} {random.choice(VARIANT_SUFFIXES)}"

    return message

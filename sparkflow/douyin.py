"""用 Playwright 驱动 Chromium，在抖音创作者中心网页版上做三件事：

  1. 扫码登录，把登录态留在 state/profiles/<账号ID>/
  2. 抓好友列表
  3. 给指定好友一个字一个字打字、按回车发送，然后确认发出去了

下面这堆 XPath 选择器是从开源项目 douyin-sparkflow（MIT 协议）抄来的。
抖音一改版，最先坏掉的就是这些选择器 —— 发不出去时先来这里排查。
"""
from __future__ import annotations

import asyncio
import os
import random
import shutil

from playwright.async_api import async_playwright

from . import logbus, store, webchat
from .message import build_message

CREATOR_HOME = "https://creator.douyin.com/"
CHAT_URL = "https://creator.douyin.com/creator-micro/data/following/chat"

# ---------- 页面选择器 ----------
FRIENDS_TAB = 'xpath=//*[@id="sub-app"]/div/div/div[1]/div[2]'
FRIEND_ITEM = (
    'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]'
    '//div[contains(@class, "semi-list-item-body semi-list-item-body-flex-start")]'
)
FRIEND_SCROLLER = (
    'xpath=//*[@id="sub-app"]/div/div[1]/div[2]/div[2]/div/div/div[3]/div/div/div/ul/div'
)
FRIEND_NAME = 'xpath=.//span[contains(@class, "item-header-name-")]'
NO_MORE_TIP = 'xpath=//div[contains(@class, "no-more-tip-ftdJnu")]'
LOADING_SPIN = 'xpath=//div[contains(@class, "semi-spin")]'

# 滚到底之后等多久 —— 抖音大约 2 秒才把下一页好友插进列表
SCROLL_WAIT_SECONDS = 2.5

# 打开这个开关，日志里会打印每次滚动前后的 scrollTop / scrollHeight，用来排查「滚不动」
SCROLL_DEBUG = bool(os.environ.get("SPARKFLOW_SCROLL_DEBUG"))

# 从一个好友条目往上爬，找第一个真正能滚的祖先（react-virtualized 的那层）
_FIND_SCROLLER_JS = """
(el) => {
  let node = el;
  while (node && node !== document.body) {
    const style = getComputedStyle(node);
    if ((style.overflowY === 'auto' || style.overflowY === 'scroll') &&
        node.scrollHeight > node.clientHeight + 20) return node;
    node = node.parentElement;
  }
  return null;
}
"""
_SCROLL_METRICS_JS = "(el) => ({top: el.scrollTop, height: el.scrollHeight})"

# 聊天输入框不是普通 input，是个 contenteditable 的 div。三级降级：
# 先找带哈希后缀的 class，找不到退到通用 textbox，最后退到页面上最后一个可编辑区。
CHAT_INPUT_SELECTORS = (
    "xpath=//div[contains(@class, 'chat-input-dccKiL')]//div[@contenteditable='true']",
    "xpath=//div[@contenteditable='true' and @role='textbox']",
    "xpath=(//div[@contenteditable='true'])[last()]",
)

# 每个输入框选择器最多等多久。前两个在 2026-08 的抖音上已经失效，
# 等太久纯属浪费 —— 一个人白等 20 秒就是这么来的。
CHAT_INPUT_WAIT_MS = 2500

# 上一次真正好使的那个选择器，下一个人先试它
_last_input_selector: str | None = None

# 按下回车后最多等多久确认发出去（输入框一清空就立刻往下走，不干等）
SEND_CONFIRM_TIMEOUT = 5.0

# 登录首页上读账号名和 ID 的位置
_IDENTITY_BASE = (
    '//*[contains(@id, "garfish_app_for_douyin_creator_pc_home")]/div/div[2]/div/div[2]/div[1]'
)
IDENTITY_ROOT = f"xpath={_IDENTITY_BASE}"
IDENTITY_UNIQUE_ID = f"xpath={_IDENTITY_BASE}/div[2]/div[1]/div[3]"
IDENTITY_NAME = f"xpath={_IDENTITY_BASE}/div[2]/div[1]/div[1]/div[1]"

LOGIN_MASK_SELECTORS = (".login-mask", ".login-guide-container", ".login-img-code-wrapper")
DISMISS_TEXTS = ("我知道了", "知道了", "好的", "确定", "稍后再说")
DISMISS_SELECTORS = (
    ".semi-modal-close",
    'button[aria-label="关闭"]',
    'button[aria-label="Close"]',
)

# 出现这几个 cookie 就说明登录成功了，比去页面上抠用户名可靠得多
AUTH_COOKIE_NAMES = {"sessionid", "sessionid_ss", "sid_guard", "sid_tt", "uid_tt"}

FAILURE_TEXTS = ("发送失败", "重新发送")

# 页面上出现这些字就是被风控了 —— 硬发下去只会更严重，直接停
RISK_TEXTS = ("安全验证", "完成验证")


# ---------- 浏览器 ----------


async def _open_browser(profile_path, headless: bool):
    """开一个带持久化目录的 Chromium。登录态就存在这个目录里，下次不用重新扫码。"""
    profile_path.mkdir(parents=True, exist_ok=True)
    playwright = await async_playwright().start()
    context = await playwright.chromium.launch_persistent_context(
        str(profile_path),
        headless=headless,
        args=["--disable-dev-shm-usage", "--no-sandbox"],
        viewport={"width": 1400, "height": 900},
    )
    context.set_default_timeout(60000)
    context.set_default_navigation_timeout(90000)
    return playwright, context


async def _close_browser(playwright, context) -> None:
    if context is not None:
        try:
            await context.close()
        except Exception:
            pass
    if playwright is not None:
        try:
            await playwright.stop()
        except Exception:
            pass


def _auth_cookies_present(cookies) -> bool:
    return any(cookie.get("name") in AUTH_COOKIE_NAMES for cookie in cookies or [])


async def _visible(page, selector: str) -> bool:
    try:
        locator = page.locator(selector).first
        return await locator.count() > 0 and await locator.is_visible()
    except Exception:
        return False


async def _dismiss_popups(page) -> None:
    """关掉「我知道了」这类挡路的弹窗。找不到就算了。"""
    for text in DISMISS_TEXTS:
        try:
            locator = page.get_by_text(text, exact=False).first
            if await locator.count() > 0 and await locator.is_visible():
                await locator.click(timeout=3000)
                await asyncio.sleep(1)
                return
        except Exception:
            continue
    for selector in DISMISS_SELECTORS:
        try:
            locator = page.locator(selector).first
            if await locator.count() > 0 and await locator.is_visible():
                await locator.click(timeout=3000)
                await asyncio.sleep(1)
                return
        except Exception:
            continue


async def _login_expired(page) -> bool:
    for selector in LOGIN_MASK_SELECTORS:
        if await _visible(page, selector):
            return True
    return False


async def _risk_control(page) -> bool:
    """抖音让你做安全验证了没有。被风控时继续发只会加重，不如停下来。"""
    for text in RISK_TEXTS:
        try:
            locator = page.get_by_text(text, exact=False).first
            if await locator.count() > 0 and await locator.is_visible():
                return True
        except Exception:
            continue
    return False


async def _ensure_login_state(context, account) -> None:
    """浏览器目录里没有登录态时，用 accounts.json 里保存的 cookie 兜一下。"""
    if _auth_cookies_present(await context.cookies()):
        return
    stored = account.get("cookies") or []
    if not stored:
        raise RuntimeError("这个账号还没有登录态，请先扫码登录")
    await context.add_cookies(stored)
    logbus.log("浏览器目录里没有登录态，已注入保存的 cookie")


# ---------- 登录 ----------


async def _read_identity(page, cookies) -> tuple[str, str]:
    """尽量从页面上读出抖音号和昵称；读不到就退回用 cookie 里的 ID。"""
    ref = ""
    name = ""
    try:
        await page.wait_for_selector(IDENTITY_ROOT, timeout=20000)
        raw_id = (await page.locator(IDENTITY_UNIQUE_ID).first.inner_text()).strip()
        ref = "".join(ch for ch in raw_id if ch.isdigit()) or raw_id
        name = (await page.locator(IDENTITY_NAME).first.inner_text()).strip()
    except Exception as exc:
        logbus.warn(f"没能从页面读出账号昵称（不影响使用）：{exc}")

    if not ref:
        for cookie in cookies or []:
            if cookie.get("name") in {"uid_tt", "sid_tt"}:
                ref = str(cookie.get("value") or "")[:16]
                break
    if not ref:
        ref = store.now_local().strftime("acct%Y%m%d%H%M%S")
    return ref, (name or ref)


async def login(timeout_seconds: int = 300) -> dict:
    """开一个看得见的 Chromium 窗口，等你用手机扫码。

    先登到临时目录，确认登录成功、拿到账号 ID 之后，再把目录改名成正式的，
    这样同一个账号重复登录不会互相污染。
    """
    pending = store.PROFILE_ROOT / "_pending_login"
    shutil.rmtree(pending, ignore_errors=True)

    playwright, context = await _open_browser(pending, headless=False)
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        logbus.log("已打开抖音创作者中心，请用手机抖音扫码登录（最多等 5 分钟）")
        await page.goto(CREATOR_HOME, wait_until="commit")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        cookies: list = []
        while loop.time() < deadline:
            try:
                cookies = await context.cookies()
            except Exception as exc:
                # 最常见的情况：你手动把那个浏览器窗口关掉了
                raise RuntimeError(
                    "浏览器窗口被关掉了，登录没完成。请重新点一次扫码登录，"
                    "扫完码等它自己关窗口就行。"
                ) from exc
            if _auth_cookies_present(cookies):
                break
            await asyncio.sleep(2)
        else:
            raise RuntimeError(f"{timeout_seconds} 秒内没检测到登录成功，已放弃")

        logbus.log("检测到登录成功，正在读取账号信息…")
        await asyncio.sleep(3)
        ref, name = await _read_identity(page, cookies)
        cookies = await context.cookies()
    finally:
        await _close_browser(playwright, context)

    target = store.profile_dir(ref)
    shutil.rmtree(target, ignore_errors=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    pending.replace(target)

    account = store.upsert_account(ref, name, cookies)
    logbus.log(f"账号已保存：{account['name']}（{ref}），共 {len(cookies)} 个 cookie")
    return account


# ---------- 好友列表 ----------


async def _open_chat_page(page, context, account) -> None:
    await _ensure_login_state(context, account)
    await page.goto(CHAT_URL, wait_until="commit")
    await page.wait_for_selector("#sub-app", timeout=60000)
    await asyncio.sleep(2)
    await _dismiss_popups(page)
    if await _login_expired(page):
        raise RuntimeError("登录已失效，请重新扫码登录")
    if await _risk_control(page):
        raise RuntimeError(
            "抖音要求做安全验证（大概是被风控了），已停止。"
            "请自己打开抖音手动过一下验证，隔几小时再试。"
        )

    try:
        await page.locator(FRIENDS_TAB).click(timeout=10000)
    except Exception:
        try:
            await page.get_by_text("朋友私信", exact=True).click(timeout=10000)
        except Exception as exc:
            raise RuntimeError("没找到「朋友私信」标签，抖音可能改版了") from exc
    await asyncio.sleep(2)


async def _scroll_friends(page) -> bool:
    """把好友列表滚到底部，返回「有没有滚出新东西」。

    这块列表是 react-virtualized 渲染的懒加载列表，滚起来要两步：
      1. 把 scrollTop 顶到底；
      2. 再在列表上真的滚一下鼠标滚轮 —— 实测光改 scrollTop 它不加载下一页，
         收到滚轮事件之后才会把下一页十来个人插进来（等约 2 秒）。
    所以「滚动成功」= scrollTop 变大 或 列表变高，两个都没有才算真滚不动了。
    """
    scroller = await _friend_scroller(page)
    if scroller is None:
        return await _scroll_by_wheel(page)

    try:
        before = await page.evaluate(_SCROLL_METRICS_JS, scroller)
        await page.evaluate("(el) => { el.scrollTop = el.scrollHeight; }", scroller)
        await asyncio.sleep(SCROLL_WAIT_SECONDS)
        middle = await page.evaluate(_SCROLL_METRICS_JS, scroller)
        if middle["top"] > before["top"] or middle["height"] > before["height"]:
            _scroll_debug("改 scrollTop 有效", before, middle)
            return True

        # 顶到底了还没长高，补一次滚轮把懒加载踹起来
        wheeled = await _wheel_over(page, scroller)
        await asyncio.sleep(SCROLL_WAIT_SECONDS)
        after = await page.evaluate(_SCROLL_METRICS_JS, scroller)
        _scroll_debug(f"补滚轮（成功={wheeled}）", before, after)
        return after["top"] > before["top"] or after["height"] > before["height"]
    except Exception as exc:
        _scroll_debug(f"滚动出错：{exc}", None, None)
        return await _scroll_by_wheel(page)


def _scroll_debug(note: str, before, after) -> None:
    """排查滚动问题用的日志，正常跑不需要看。"""
    if not SCROLL_DEBUG:
        return
    logbus.log(f"[滚动] {note} before={before} after={after}")


async def _friend_scroller(page):
    """找出好友列表真正的滚动容器。

    写死的 FRIEND_SCROLLER 那条 XPath 在 2026-08 的抖音上已经找不到了，所以改成
    从第一个好友条目往上爬，找第一个「能滚的」祖先节点（react-virtualized 的那层）。
    爬不到才退回用写死的 XPath 试一下。
    """
    try:
        first = await page.locator(FRIEND_ITEM).first.element_handle(timeout=10000)
    except Exception:
        first = None

    if first is not None:
        try:
            handle = await page.evaluate_handle(_FIND_SCROLLER_JS, first)
            element = handle.as_element()
            if element is not None:
                return element
        except Exception:
            pass

    try:
        return await page.locator(FRIEND_SCROLLER).element_handle(timeout=3000)
    except Exception:
        return None


async def _wheel_over(page, element) -> bool:
    """把鼠标移到某个元素中间滚一下滚轮。滚不了返回 False。"""
    try:
        box = await element.bounding_box()
        if not box:
            return False
        size = page.viewport_size or {"width": 1400, "height": 900}
        x = min(max(box["x"] + box["width"] / 2, 1), size["width"] - 2)
        y = min(max(box["y"] + box["height"] / 2, 1), size["height"] - 2)
        await page.mouse.move(x, y)
        await page.mouse.wheel(0, 800)
        return True
    except Exception:
        return False


async def _scroll_by_wheel(page) -> bool:
    """最后的退路（连滚动容器都找不到时）：在好友条目上滚滚轮，看内容有没有变。"""
    try:
        items = page.locator(FRIEND_ITEM)
        if await items.count() == 0:
            return False
        before = await _visible_friend_names(page)
        if not await _wheel_over(page, await items.first.element_handle(timeout=5000)):
            return False
        await asyncio.sleep(SCROLL_WAIT_SECONDS)
        return await _visible_friend_names(page) != before
    except Exception:
        return False


async def _visible_friend_names(page) -> list[str]:
    names: list[str] = []
    items = page.locator(FRIEND_ITEM)
    try:
        count = await items.count()
    except Exception:
        return names
    for index in range(count):
        try:
            name = (await items.nth(index).locator(FRIEND_NAME).inner_text()).strip()
        except Exception:
            name = ""
        names.append(name)
    return names


async def check_login(account: dict) -> dict:
    """只看登录态好不好，一条消息都不发。

    排错用：最担心的就是保存的 cookie 还认不认、抖音会不会弹安全验证。
    这个函数把私信页打开、把最近会话列表读一遍就退出，
    所以随便跑几次都没有副作用。
    """
    config = store.load_config()
    ref = account["ref"]
    targets = list(account.get("targets") or [])
    playwright, context = await _open_browser(
        store.profile_dir(ref), headless=not config.get("showBrowser")
    )
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        await _ensure_login_state(context, account)
        await webchat.open_chat(page)
        logbus.log("私信页打开成功：登录态有效，也没有被要求安全验证")

        try:
            names = [
                text.strip()
                for text in await page.locator(webchat.CONVERSATION_TITLES).all_inner_texts()
            ]
        except Exception as exc:
            logbus.warn(f"最近会话列表没读出来（不一定是坏事，真发的时候会重试）：{exc}")
            names = []

        found = [name for name in targets if name in names]
        missing = [name for name in targets if name not in names]
        logbus.log(f"最近会话列表读到 {len(names)} 个会话，其中 {len(found)}/{len(targets)} 个是维护对象")
        if missing:
            logbus.log(f"没直接出现在列表里的 {len(missing)} 个（真发的时候会用搜索兜底）：{'、'.join(missing)}")
        return {"conversations": len(names), "found": found, "missing": missing}
    finally:
        await _close_browser(playwright, context)


async def fetch_friends(account: dict) -> list[str]:
    """把好友列表整个滚一遍收集名字。抖音是懒加载，只能边滚边收。"""
    config = store.load_config()
    playwright, context = await _open_browser(
        store.profile_dir(account["ref"]), headless=not config.get("showBrowser")
    )
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        await _open_chat_page(page, context, account)

        collected: list[str] = []
        seen: set[str] = set()
        idle_rounds = 0
        stuck_rounds = 0
        spin_waits = 0
        reached_end = False

        for _ in range(80):
            added = 0
            for name in await _visible_friend_names(page):
                if name and name not in seen:
                    seen.add(name)
                    collected.append(name)
                    added += 1
            if added:
                logbus.log(f"已收集到 {len(collected)} 个好友…")

            if await _visible(page, NO_MORE_TIP):
                logbus.log("列表到底了")
                reached_end = True
                break

            # 还在转圈说明下一页正在加载，等一下再滚，这一轮不算「滚不动」
            if spin_waits < 3 and await _visible(page, LOADING_SPIN):
                spin_waits += 1
                await asyncio.sleep(1.5)
                continue
            spin_waits = 0

            moved = await _scroll_friends(page)
            idle_rounds = 0 if added else idle_rounds + 1
            stuck_rounds = 0 if moved else stuck_rounds + 1
            # 连着 4 轮既没滚动、也没加载出新内容，就是真到底了
            # （抖音那个「没有更多」的提示现在不出现了，只能这么判断）
            if stuck_rounds >= 4:
                reached_end = True
                break
            if idle_rounds >= 10:
                break

        if reached_end:
            logbus.log(f"好友列表刷新完成，共 {len(collected)} 个")
        else:
            logbus.warn(
                f"滚到第 {len(collected)} 个就停了，可能没到底（下面的好友这次没收到）"
            )
        return collected
    finally:
        await _close_browser(playwright, context)


# ---------- 发送 ----------


async def _locate_chat_input(page):
    """找聊天输入框。

    三个选择器逐个试，但每个只等 CHAT_INPUT_WAIT_MS ——
    以前每个等 10 秒，而前两个在现在的抖音上已经失效，光超时就白等 20 秒。
    找到之后记住是哪个（_last_input_selector），下一个人直接从它开始试。
    """
    global _last_input_selector

    order = list(CHAT_INPUT_SELECTORS)
    if _last_input_selector in order:
        order.remove(_last_input_selector)
        order.insert(0, _last_input_selector)

    last_error = None
    for selector in order:
        locator = page.locator(selector).first
        try:
            await locator.wait_for(state="visible", timeout=CHAT_INPUT_WAIT_MS)
            await locator.click(timeout=CHAT_INPUT_WAIT_MS)
            _last_input_selector = selector
            return locator, selector
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"没找到聊天输入框：{last_error}")


async def _read_input_text(chat_input) -> str:
    try:
        raw = await chat_input.evaluate("(node) => node.innerText || node.textContent || ''")
        return str(raw or "").strip()
    except Exception:
        return ""


async def _confirm_sent(page, chat_input, message: str) -> tuple[bool, str]:
    """确认消息真的发出去了。

    基础版看三件事：页面上没有失败提示、输入框被清空了、消息内容出现在会话里。
    比 douyin-sparkflow 弱一档（它还监听抖音的 IM 请求看服务器回执），
    但足够区分「发出去了」和「没发出去」，而且出问题时容易看懂。
    """
    body = ""
    try:
        body = await page.inner_text("body", timeout=10000)
    except Exception:
        pass

    for text in FAILURE_TEXTS:
        if text in body:
            return False, f"页面上出现了「{text}」"

    leftover = await _read_input_text(chat_input)
    if leftover:
        return False, f"输入框没被清空，残留：{leftover[:30]}"

    probe = message.split("\n")[0].strip()[:20]
    if probe and probe not in body:
        return False, "输入框清空了，但会话里没找到刚发的内容"

    return True, "输入框已清空，消息出现在会话里"


async def _wait_input_cleared(chat_input) -> bool:
    """等输入框被清空 —— 清空就说明抖音收下这条了，别干等固定秒数。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SEND_CONFIRM_TIMEOUT
    while loop.time() < deadline:
        if not await _read_input_text(chat_input):
            return True
        await asyncio.sleep(0.25)
    return False


async def _type_and_send(page, message: str, type_delay: int) -> tuple[bool, str]:
    chat_input, selector = await _locate_chat_input(page)
    logbus.log(f"用输入框选择器：{selector}")

    lines = message.split("\n")
    for index, line in enumerate(lines):
        await chat_input.type(line, delay=type_delay)
        if index < len(lines) - 1:
            await chat_input.press("Shift+Enter")

    await chat_input.press("Enter")
    await _wait_input_cleared(chat_input)
    await asyncio.sleep(0.4)   # 留一点时间让消息气泡渲染出来，下面要在会话里找它
    return await _confirm_sent(page, chat_input, message)


async def send_round(account: dict, only_unsent: bool = True) -> dict:
    """给这个账号选中的好友各发一条。返回 {sent, failed, skipped, notFound}。"""
    config = store.load_config()
    ref = account["ref"]
    targets = list(account.get("targets") or [])
    if not targets:
        raise RuntimeError("还没勾选要维护的好友")

    skipped: list[str] = []
    if only_unsent:
        fresh = store.find_account(ref) or account
        pending = []
        for name in targets:
            (skipped if store.sent_today(fresh, name) else pending).append(name)
        targets = pending

    result = {"sent": [], "failed": [], "skipped": skipped, "notFound": []}
    if skipped:
        logbus.log(f"今天已经发过、跳过 {len(skipped)} 个：{'、'.join(skipped)}")
    if not targets:
        logbus.log("今天该发的都发完了")
        return result

    logbus.log(f"本轮要发 {len(targets)} 个：{'、'.join(targets)}")
    channel = str(config.get("sendChannel") or "webchat").strip().lower()
    playwright, context = await _open_browser(
        store.profile_dir(ref), headless=not config.get("showBrowser")
    )
    try:
        page = context.pages[0] if context.pages else await context.new_page()
        if channel == "webchat":
            # 新路子：抖音网页版私信页，按名字在最近会话列表里直接点开，不用滚好友列表
            await _ensure_login_state(context, account)
            try:
                await webchat.open_chat(page)
            except webchat.NotReady as exc:
                logbus.warn(f"网页版私信页不认识（{exc}），这一轮退回创作者中心老路")
                channel = "creator"
        if channel == "webchat":
            logbus.log("走网页版私信通道")
            await _deliver_via_webchat(page, ref, targets, config, result)
        else:
            logbus.log("走创作者中心通道（靠滚好友列表找人）")
            await _open_chat_page(page, context, account)
            await _deliver_targets(page, ref, targets, config, result)
    finally:
        await _close_browser(playwright, context)

    logbus.log(
        f"本轮结束：成功 {len(result['sent'])}，失败 {len(result['failed'])}，"
        f"没在列表里找到 {len(result['notFound'])}"
    )
    return result


async def _wait_between(config: dict) -> None:
    """两个人之间随机等一会儿。设成 0 就一点不等。"""
    wait = random.uniform(
        float(config.get("minIntervalSeconds", 20)),
        float(config.get("maxIntervalSeconds", 60)),
    )
    if wait <= 0:
        return
    logbus.log(f"等 {wait:.0f} 秒再发下一个")
    await asyncio.sleep(wait)


async def _deliver_via_webchat(page, ref: str, targets: list[str], config: dict, result: dict) -> None:
    """网页版私信通道：按名字一个个点开会话直接发，完全不碰好友列表。"""
    for index, name in enumerate(targets):
        try:
            await webchat.open_target(page, name)
        except webchat.TargetNotFound as exc:
            result["notFound"].append(name)
            logbus.error(f"「{name}」没打开：{exc}")
            continue
        except (webchat.LoginExpired, webchat.RiskControl):
            # 登录失效 / 被风控，后面的人也别试了
            result["notFound"].extend(targets[index:])
            raise
        except Exception as exc:
            result["failed"].append(name)
            store.record_send(ref, name, "", False, str(exc))
            logbus.error(f"打开「{name}」的聊天出错：{exc}")
            continue

        fresh = store.find_account(ref) or {}
        message = build_message(config, previous_message=store.last_message_to(fresh, name))
        logbus.log(f"给「{name}」发：{message[:40]}")

        # 先记一条「结果未知」再按发送。万一确认那步崩了，今天也不会重复发第二条。
        store.mark_pending(ref, name, message)
        try:
            ok, detail = await webchat.send_text(page, message)
        except Exception as exc:
            ok, detail = False, str(exc)
        store.record_send(ref, name, message, ok, detail)

        if ok:
            result["sent"].append(name)
            logbus.log(f"「{name}」发送成功（{detail}）")
        else:
            result["failed"].append(name)
            logbus.error(f"「{name}」发送失败：{detail}")

        if index < len(targets) - 1:
            await _wait_between(config)


async def _deliver_targets(page, ref: str, targets: list[str], config: dict, result: dict) -> None:
    """边滚好友列表边发。看到一个要发的就点进去发，发完继续在当前视野里找下一个。"""
    remaining = list(targets)
    type_delay = int(config.get("typeDelayMs", 60))
    stuck_rounds = 0

    for _ in range(120):
        if not remaining:
            break

        names = await _visible_friend_names(page)
        hit = next(((i, n) for i, n in enumerate(names) if n in remaining), None)

        if hit is None:
            if await _visible(page, NO_MORE_TIP):
                break
            moved = await _scroll_friends(page)
            stuck_rounds = 0 if moved else stuck_rounds + 1
            if stuck_rounds >= 4:
                break
            continue

        stuck_rounds = 0
        index, name = hit
        remaining.remove(name)

        try:
            await page.locator(FRIEND_ITEM).nth(index).click(timeout=10000)
            await asyncio.sleep(0.6)   # 会话切换的动画时间；输入框本身下面会等
            await _dismiss_popups(page)
            if await _login_expired(page):
                raise RuntimeError("登录已失效，请重新扫码登录")

            fresh = store.find_account(ref) or {}
            message = build_message(config, previous_message=store.last_message_to(fresh, name))
            logbus.log(f"给「{name}」发：{message[:40]}")

            # 先占位记「结果未知」，确认那步崩了也不会明天重复发（见 store.mark_pending）
            store.mark_pending(ref, name, message)
            ok, detail = await _type_and_send(page, message, type_delay)
            store.record_send(ref, name, message, ok, detail)
            if ok:
                result["sent"].append(name)
                logbus.log(f"「{name}」发送成功（{detail}）")
            else:
                result["failed"].append(name)
                logbus.error(f"「{name}」发送失败：{detail}")
        except Exception as exc:
            result["failed"].append(name)
            store.record_send(ref, name, "", False, str(exc))
            logbus.error(f"「{name}」出错：{exc}")

        if remaining:
            await _wait_between(config)

    result["notFound"].extend(remaining)
    if remaining:
        logbus.warn(
            f"这些好友没在列表里找到：{'、'.join(remaining)}"
            "（好友列表懒加载，抖音刷太频繁时只肯给前面几个人，隔几分钟再试）"
        )









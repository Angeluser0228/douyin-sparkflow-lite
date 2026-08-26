"""抖音网页版私信页通道（https://www.douyin.com/chat）。

和 douyin.py 里的创作者中心通道相比，这条路最大的好处是**不用滚好友列表**：
左边就是最近会话列表，按名字精确匹配点开就行，找不到再用搜索框兜底。
天天维护火花的人本来就排在最近会话最前面，所以基本一点就中。

创作者中心那条路得把 react-virtualized 虚拟列表一页页滚出来才能找到人，
排在第 13 个的好友经常根本没加载出来 —— 这就是之前「显示完成、其实没发送」的根因。

选择器和确认思路参考开源项目 douyin-auto-fire（BEER-BELLY-DU）。
抖音一改版最先坏的就是这些选择器，发不出去先来这里排查。
"""
from __future__ import annotations

import asyncio
import secrets

CHAT_URL = "https://www.douyin.com/chat"

# ---------- 页面选择器 ----------
SEARCH_INPUTS = (
    'input[placeholder*="搜索"]',
    '[role="textbox"][placeholder*="搜索"]',
    'input[aria-label*="搜索"]',
)
LOGIN_REQUIRED_MARKERS = ("text=扫码登录", "text=验证码登录", "text=登录后")
RISK_MARKERS = ("text=安全验证", "text=完成验证", "text=验证身份")

# 左侧会话列表里的好友名字，以及从名字往上找「整行」的两种写法
CONVERSATION_TITLES = '[class*="conversationConversationItemtitle"]'
CONVERSATION_ROW_XPATHS = (
    "xpath=ancestor::*[@data-e2e='conversation-item'][1]",
    "xpath=ancestor::*[contains(@class, 'conversationConversationItem')][1]",
)
CONVERSATION_ROWS = (
    '[data-e2e="conversation-item"]',
    '[class*="conversationConversationItem"]',
)

# 搜索面板里的结果项，以及结果项上那个「发消息」按钮。
# 注意：得点「发消息」，直接点搜索结果里那行不一定能把输入框挂出来。
SEARCH_RESULT_ITEMS = '[class*="SearchPanelitem"]'
SEARCH_RESULT_BUTTON = '[class*="SearchPanelitemchat_btn"]'

# 右边聊天窗口的标题栏 —— 用来确认「点开的确实是这个人」
CHAT_PANEL_MARKERS = (
    '[class*="RightPanelHeader"]',
    '[class*="chatHeader"]',
    '[class*="ChatHeader"]',
)

# 输入框是 Draft.js 编辑器，不是普通 input
MESSAGE_INPUTS = (
    '[data-contents="true"]',
    '.DraftEditor-editor [contenteditable="true"]',
    '[contenteditable="true"][data-placeholder*="发送消息"]',
    '[contenteditable="true"][aria-label*="消息"]',
    '[contenteditable="true"]',
)
SEND_BUTTONS = (
    '[class*="messageMsgInputpublishBtn"]',
    ".e2e-send-msg-bt",
    'button[aria-label*="发送"]',
)

# 会话里「最后一条我自己发的」气泡。发送前给它打个随机标记，发送后等到出现
# 一个不一样的气泡、且内容里有刚发的文字 —— 这才叫真发出去了。
# 比「输入框清空了」靠谱得多：输入框清空只说明抖音收下了这次输入。
LATEST_OUTGOING = (
    '.messageMessageListlist [data-index="0"] '
    ".messageMessageBoxmessageBox:has(.messageMessageBoxcontentBox.messageMessageBoxisFromMe)"
)
ANCHOR_ATTR = "data-sparkflow-anchor"
FAILURE_MARKERS = ("text=发送失败", '[aria-label*="重试"]', '[class*="sendFailed"]')
FAILURE_TEXTS = ("发送失败", "重新发送")

SEARCH_BOX_RETRIES = 3
OPEN_TARGET_TIMEOUT_MS = 12000
CONFIRM_OPEN_TIMEOUT = 8.0
CONFIRM_SEND_TIMEOUT_MS = 8000
# 等文字写进输入框最多多久（正常 0.5 秒内就好了）
EDITOR_WRITE_TIMEOUT = 2.5

# 从一个节点往上爬，找第一个真正能滚的祖先（会话列表也是懒加载的）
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

# 输入框里现在有什么字。表情同样会被换成 <img>，抠出来的字可能比实际内容短。
_EDITOR_TEXT_JS = """
() => {
  const nodes = [...document.querySelectorAll('[contenteditable="true"]')];
  let best = '';
  for (const node of nodes) {
    const text = (node.innerText || node.textContent || '').trim();
    if (text.length > best.length) best = text;
  }
  return best;
}
"""

# 判断「有没有冒出一条新的、我发的消息」。
# 注意抖音会把表情换成 <img>，富文本有时候连 textContent 都抠不出字来
# （实测「✨今日火花+1」发出去之后气泡里一个字都读不到），
# 所以文字只当加分项：抠得出来就比对，抠不出来只要有新气泡就算发出去了。
_NEW_BUBBLE_JS = """
([selector, anchor, previous, expected]) => {
  const bubble = document.querySelector(selector);
  if (!bubble) return false;
  const content = bubble.querySelector('[data-e2e="msg-item-content"]') || bubble;
  const isNew = bubble.getAttribute('data-sparkflow-anchor') !== anchor ||
                content.innerHTML !== previous;
  if (!isNew) return false;
  if (!expected) return true;
  const clean = (value) => (value || '').replace(/[\\s\\u200B\\u200C\\u200D\\uFEFF]+/g, ' ').trim();
  const text = clean(content.innerText || content.textContent || '');
  if (!text) return true;
  return text.includes(clean(expected));
}
"""


class LoginExpired(RuntimeError):
    """登录态没了，得重新扫码。"""


class RiskControl(RuntimeError):
    """抖音弹了安全验证 —— 别硬来，停。"""


class NotReady(RuntimeError):
    """页面不是预期的样子（多半改版了）。调用方可以退回老通道。"""


class TargetNotFound(RuntimeError):
    """会话列表和搜索里都找不到这个人。"""


# ---------- 小工具 ----------


async def _visible(page, selector: str, timeout_ms: int) -> bool:
    try:
        await page.locator(selector).first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


async def _any_visible(page, selectors, timeout_ms: int) -> bool:
    """一组选择器里有一个可见就算命中。总时长平摊到每个选择器上，别累加。"""
    per_selector = max(250, timeout_ms // max(1, len(selectors)))
    for selector in selectors:
        if await _visible(page, selector, per_selector):
            return True
    return False


async def _first_visible(page, selectors, timeout_ms: int):
    per_selector = max(500, timeout_ms // max(1, len(selectors)))
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            await locator.wait_for(state="visible", timeout=per_selector)
            return locator
        except Exception:
            continue
    raise NotReady("找不到页面元素，试过：" + "、".join(selectors))


async def _guard(page) -> None:
    """先看有没有安全验证、有没有被踢出登录 —— 这两种情况都别继续操作。"""
    if await _any_visible(page, RISK_MARKERS, 2000):
        raise RiskControl(
            "抖音弹了安全验证，已停止。请自己打开抖音网页版手动过一下验证，过几小时再跑。"
        )
    if await _any_visible(page, LOGIN_REQUIRED_MARKERS, 2000):
        raise LoginExpired("抖音登录态已失效，请重新扫码登录")


# ---------- 打开私信页 ----------


async def open_chat(page) -> None:
    """打开网页版私信页，等到搜索框出现才算就绪。

    私信页是单页应用，搜索框是页面加载完之后由 JS 异步挂上去的，冷启动偶尔挂不上。
    所以这里重试几次、第一次失败先刷新一下，别把「渲染慢」误判成「登录失效」。
    """
    await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=60000)
    await _guard(page)

    for attempt in range(1, SEARCH_BOX_RETRIES + 1):
        if await _any_visible(page, SEARCH_INPUTS, 15000):
            await asyncio.sleep(2)      # 等会话列表把人渲染出来
            return
        await _guard(page)
        if attempt == 1:
            try:
                await page.reload(wait_until="domcontentloaded", timeout=60000)
            except Exception:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=60000)
        else:
            await asyncio.sleep(1.5)
    raise NotReady("私信页打开了，但一直没等到搜索框（抖音可能改版了）")


# ---------- 找人、点开聊天 ----------


async def open_target(page, name: str, retries: int = 1) -> None:
    """把和这个人的聊天窗口点开。失败会重试一次（页面偶尔渲染慢）。"""
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            await _open_target_once(page, name)
            return
        except (LoginExpired, RiskControl):
            raise
        except Exception as exc:
            last = exc
            if attempt < retries:
                await asyncio.sleep(2)
    raise last if last is not None else TargetNotFound(f"没能打开和「{name}」的聊天")


async def _open_target_once(page, name: str) -> None:
    await _reset_search(page)
    row = await _conversation_row(page, name, OPEN_TARGET_TIMEOUT_MS)
    if row is None:
        row = await _search_row(page, name)
    if row is None:
        raise TargetNotFound(f"最近会话列表和搜索里都没找到「{name}」")
    await row.click(force=True, timeout=10000)
    await _confirm_opened(page, name)


async def _reset_search(page) -> None:
    """把搜索框清空。上一个人是搜出来的时候，搜索面板会盖住会话列表。"""
    for selector in SEARCH_INPUTS:
        locator = page.locator(selector).first
        try:
            if not await locator.count() or not await locator.is_visible():
                continue
            if not (await locator.input_value() or "").strip():
                return
            await locator.fill("")
            await asyncio.sleep(0.8)
            return
        except Exception:
            continue


async def _conversation_row(page, name: str, timeout_ms: int):
    """在左侧会话列表里按名字**完全相同**找人，返回那一整行。

    只认完全相同，避免「小明」点进「小明的哥哥」那种事。
    一轮找不到就把列表往下滚一屏再找 —— 会话列表也是懒加载的。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_ms / 1000
    titles = page.locator(CONVERSATION_TITLES)
    while True:
        try:
            count = await titles.count()
        except Exception:
            count = 0
        for index in range(count):
            title = titles.nth(index)
            try:
                text = (await title.inner_text()).strip()
            except Exception:
                continue
            if text != name:
                continue
            for xpath in CONVERSATION_ROW_XPATHS:
                row = title.locator(xpath)
                try:
                    if await row.count():
                        return row.first
                except Exception:
                    continue
            return title        # 连整行都找不到，那就直接点名字这块
        if loop.time() >= deadline:
            return None
        if not await _scroll_conversations(page):
            await asyncio.sleep(1)


async def _scroll_conversations(page) -> bool:
    """会话列表往下滚一屏，返回「有没有真的滚动」。"""
    try:
        first = await page.locator(CONVERSATION_TITLES).first.element_handle(timeout=3000)
    except Exception:
        return False
    if first is None:
        return False
    try:
        handle = await page.evaluate_handle(_FIND_SCROLLER_JS, first)
        scroller = handle.as_element()
        if scroller is None:
            return False
        before = await page.evaluate("(el) => el.scrollTop", scroller)
        await page.evaluate(
            "(el) => { el.scrollTop = el.scrollTop + el.clientHeight * 0.9; }", scroller
        )
        await asyncio.sleep(1)
        after = await page.evaluate("(el) => el.scrollTop", scroller)
        return after > before
    except Exception:
        return False


async def _search_row(page, name: str):
    """会话列表里没这个人（比如很久没聊），用搜索框兜底。"""
    try:
        search = await _first_visible(page, SEARCH_INPUTS, 8000)
        await search.click()
        await search.fill("")
        await search.fill(name)
    except Exception:
        return None
    await asyncio.sleep(1.5)

    items = page.locator(SEARCH_RESULT_ITEMS).filter(has_text=name)
    try:
        for index in range(await items.count()):
            button = items.nth(index).locator(SEARCH_RESULT_BUTTON).first
            if await button.count():
                return button       # 搜索结果里的「发消息」按钮才是对的入口
    except Exception:
        pass

    for selector in CONVERSATION_ROWS:
        rows = page.locator(selector).filter(has_text=name)
        try:
            if await rows.count():
                return rows.first
        except Exception:
            continue
    return None


async def _composer_visible(page) -> bool:
    for selector in MESSAGE_INPUTS:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                return True
        except Exception:
            continue
    return False


async def _confirm_opened(page, name: str) -> None:
    """确认右边打开的确实是这个人的聊天窗口，不是点歪了。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CONFIRM_OPEN_TIMEOUT
    while True:
        for selector in CHAT_PANEL_MARKERS:
            try:
                if await page.locator(selector).filter(has_text=name).first.count():
                    return
            except Exception:
                continue
        # 标题栏 class 变了也不至于放弃：输入框在 + 页面上有这个名字，就认了
        if await _composer_visible(page):
            try:
                body = (await page.locator("body").inner_text())[:1500]
            except Exception:
                body = ""
            if name in body:
                return
        if loop.time() >= deadline:
            raise RuntimeError(f"点开「{name}」之后没能确认聊天窗口打开了")
        await asyncio.sleep(0.5)


# ---------- 发送 ----------


async def send_text(page, message: str) -> tuple[bool, str]:
    """在当前打开的聊天窗口里发一条文字，返回（成不成，怎么判断的）。"""
    editor = await _first_visible(page, MESSAGE_INPUTS, 8000)
    await editor.click()

    # 一次性塞进去，不逐字打 —— 打字动画只是给人看的，快点更好
    lines = message.split("\n")
    for index, line in enumerate(lines):
        if line:
            await page.keyboard.insert_text(line)
        if index < len(lines) - 1:
            await page.keyboard.press("Shift+Enter")

    probe = _probe_text(message)
    written, why = await _editor_written(page, probe)
    if not written:
        return False, why

    before = await _mark_latest_outgoing(page)
    await asyncio.sleep(0.2)
    await _trigger_send(page)
    return await _confirm_sent(page, before, message)


def _probe_text(message: str) -> str:
    """拿消息的第一行前 20 个字当「找它有没有发出去」的特征串。"""
    for line in message.split("\n"):
        line = line.strip()
        if line:
            return line[:20]
    return ""


async def _editor_written(page, probe: str) -> tuple[bool, str]:
    """确认文字真的写进了输入框。返回（写进去了没，没写进去的原因）。

    不能直接要求「输入框里能找到这段文字」：表情会被抖音换成 <img>，
    模板「✨今日火花+1」抠出来只剩「今日火花+1」，硬比对会永远不通过、结果一条都发不出去。
    所以退一步：能对上最好；对不上就看输入框有没有内容、且内容已经不再变化。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + EDITOR_WRITE_TIMEOUT
    previous = None
    latest = ""
    while True:
        try:
            latest = str(await page.evaluate(_EDITOR_TEXT_JS) or "").strip()
        except Exception:
            latest = ""
        if probe and latest and probe in latest:
            return True, "文字已写进输入框"
        # 输入框有内容、而且连续两次读到的一样 —— 说明打字打完了，只是抠不全（表情）
        if latest and latest == previous:
            return True, "输入框已有内容（表情抠不出字，只核对到内容不再变化）"
        previous = latest
        if loop.time() >= deadline:
            break
        await asyncio.sleep(0.2)
    if latest:
        return True, "输入框已有内容（没能和消息完全对上，可能是表情）"
    return False, "文字没能写进输入框"


async def _trigger_send(page) -> None:
    """有发送按钮就点按钮，没有就按回车。"""
    for selector in SEND_BUTTONS:
        locator = page.locator(selector).first
        try:
            if await locator.count() and await locator.is_visible():
                await locator.click(timeout=5000)
                return
        except Exception:
            continue
    await page.keyboard.press("Enter")


async def _mark_latest_outgoing(page) -> tuple[str, str]:
    """给「当前最后一条我发的消息」打个随机标记，并记下它的内容。

    发送之后只要出现一个标记不一样、或者内容不一样的气泡，就说明是新消息。
    会话里本来一条我发的消息都没有时返回空内容，那时候「出现任何气泡」就算成功。
    """
    anchor = secrets.token_hex(8)
    latest = page.locator(LATEST_OUTGOING).first
    try:
        if not await latest.count():
            return anchor, ""
        content = latest.locator('[data-e2e="msg-item-content"]').first
        previous = (
            await content.inner_html() if await content.count() else await latest.inner_html()
        )
        await latest.evaluate(
            "(el, value) => el.setAttribute('data-sparkflow-anchor', value)", anchor
        )
        return anchor, previous
    except Exception:
        return anchor, ""


async def _clear_anchors(page) -> None:
    try:
        await page.locator(f"[{ANCHOR_ATTR}]").evaluate_all(
            "(nodes) => nodes.forEach((n) => n.removeAttribute('data-sparkflow-anchor'))"
        )
    except Exception:
        pass


async def _confirm_sent(page, before: tuple[str, str], message: str) -> tuple[bool, str]:
    """等会话里出现一个新的、内容对得上的己方气泡。"""
    anchor, previous = before
    probe = _probe_text(message)
    try:
        try:
            await page.wait_for_function(
                _NEW_BUBBLE_JS,
                arg=[LATEST_OUTGOING, anchor, previous, probe],
                timeout=CONFIRM_SEND_TIMEOUT_MS,
            )
        except Exception:
            # 气泡的 class 名抖音也会改。等不到就退回弱一点的判断，
            # 别把「认不出气泡」当成「没发出去」——那样会重复发。
            return await _fallback_confirm(page, probe)

        await asyncio.sleep(0.8)     # 发失败的红叹号是稍后才出来的
        latest = page.locator(LATEST_OUTGOING).first
        for selector in FAILURE_MARKERS:
            marker = latest.locator(selector).first
            try:
                if await marker.count() and await marker.is_visible():
                    return False, "气泡上出现了发送失败的提示"
            except Exception:
                continue
        return True, "会话里出现了新的己方消息气泡"
    finally:
        await _clear_anchors(page)


async def _editor_text(page) -> str:
    try:
        return str(await page.evaluate(_EDITOR_TEXT_JS) or "").strip()
    except Exception:
        return ""


async def _fallback_confirm(page, probe: str) -> tuple[bool, str]:
    """认不出气泡时的退路。

    判断顺序：页面上有没有「发送失败」→ 输入框有没有被清空 → 会话里能不能找到这段文字。
    最后一条只是加分项：表情消息在页面上读不出文字，硬要求它就会把发出去的消息误判成失败、
    结果明天重复发一遍。宁可偶尔多信一次，也别重复骚扰好友。
    """
    body = ""
    try:
        body = await page.inner_text("body", timeout=8000)
    except Exception:
        pass

    for text in FAILURE_TEXTS:
        if text in body:
            return False, f"页面上出现了「{text}」"

    leftover = await _editor_text(page)
    if leftover:
        return False, f"输入框没被清空，残留：{leftover[:30]}"
    if probe and probe in body:
        return True, "没认出消息气泡，退回用「输入框清空 + 会话里有这段文字」确认"
    return True, "没认出消息气泡，只确认到输入框被清空、页面上没有发送失败提示"

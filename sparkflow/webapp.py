"""网页控制台（FastAPI）。

只绑定 127.0.0.1，也就是只有这台电脑能打开，所以没做登录密码。
如果你以后要把它放到服务器上、让外网能访问，必须先加上认证，
否则任何人打开网页就能用你的抖音号发消息。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from . import douyin, jobs, logbus, store

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="SparkFlow Lite")


def _public_account(account: dict) -> dict:
    """给网页用的账号信息，不含 cookie。"""
    history = account.get("history") or {}
    targets = account.get("targets") or []
    return {
        "ref": account.get("ref"),
        "name": account.get("name"),
        "enabled": bool(account.get("enabled", True)),
        "loginAt": account.get("loginAt", ""),
        "cookieCount": len(account.get("cookies") or []),
        "friends": account.get("friends") or [],
        "friendsUpdatedAt": account.get("friendsUpdatedAt", ""),
        "targets": targets,
        "sentToday": [name for name in targets if store.sent_today(account, name)],
        "pendingToday": [name for name in targets if store.pending_today(account, name)],
        "history": {
            name: {
                "ok": entry.get("ok"),
                "status": entry.get("status", ""),
                "sentAt": entry.get("sentAt", ""),
                "detail": entry.get("detail", ""),
                "message": entry.get("message", ""),
            }
            for name, entry in history.items()
        },
    }


def _require_account(ref: str) -> dict:
    account = store.find_account(ref)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    return account


@app.get("/")
async def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {"title": "SparkFlow Lite"})


@app.get("/api/state")
async def api_state():
    return {
        "config": store.load_config(),
        "accounts": [_public_account(item) for item in store.load_accounts()],
        "job": jobs.snapshot(),
        "today": store.today_str(),
        "inSendWindow": store.in_send_window(),
    }


@app.get("/api/logs")
async def api_logs(since: int = 0):
    return {"entries": logbus.since(since), "latest": logbus.latest_seq()}


@app.post("/api/config")
async def api_config(payload: dict = Body(...)):
    allowed = {
        "messageTemplate",
        "useHitokoto",
        "hitokotoTypes",
        "sendWindow",
        "typeDelayMs",
        "minIntervalSeconds",
        "maxIntervalSeconds",
        "showBrowser",
        "sendChannel",
    }
    changes = {key: value for key, value in payload.items() if key in allowed}
    return store.save_config(changes)


@app.post("/api/login")
async def api_login():
    try:
        jobs.start("扫码登录", douyin.login)
    except jobs.Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/accounts/{ref}/friends")
async def api_refresh_friends(ref: str):
    account = _require_account(ref)

    async def work():
        friends = await douyin.fetch_friends(account)
        # 抖音列表是懒加载的，有时候滚不到底只收到一部分。
        # 这时候直接覆盖会把上次收到的好友弄丢，所以合并：新收到的排前面，
        # 上次有、这次没收到的接在后面。
        known = (store.find_account(ref) or {}).get("friends") or []
        merged = list(friends)
        kept = [name for name in known if name not in set(friends)]
        merged.extend(kept)
        if kept:
            logbus.warn(f"这次没收到但上次有的 {len(kept)} 个好友先留着：{'、'.join(kept)}")
        store.update_account(
            ref,
            {
                "friends": merged,
                "friendsUpdatedAt": store.now_local().isoformat(timespec="seconds"),
            },
        )
        return f"好友 {len(merged)} 个"

    try:
        jobs.start(f"刷新好友列表（{account['name']}）", work)
    except jobs.Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/api/accounts/{ref}/targets")
async def api_set_targets(ref: str, payload: dict = Body(...)):
    _require_account(ref)
    targets = [str(name) for name in (payload.get("targets") or [])]
    store.update_account(ref, {"targets": targets})
    logbus.log(f"已保存 {len(targets)} 个维护对象")
    return {"ok": True, "targets": targets}


@app.post("/api/accounts/{ref}/enabled")
async def api_set_enabled(ref: str, payload: dict = Body(...)):
    _require_account(ref)
    store.update_account(ref, {"enabled": bool(payload.get("enabled"))})
    return {"ok": True}


@app.delete("/api/accounts/{ref}")
async def api_delete_account(ref: str):
    if jobs.is_busy():
        raise HTTPException(status_code=409, detail="有任务在跑，先等它结束")
    if not store.delete_account(ref):
        raise HTTPException(status_code=404, detail="账号不存在")
    logbus.log(f"已删除账号 {ref}")
    return {"ok": True}


@app.post("/api/accounts/{ref}/send")
async def api_send(ref: str, payload: dict = Body(default={})):
    account = _require_account(ref)
    only_unsent = bool(payload.get("onlyUnsent", True))

    async def work():
        result = await douyin.send_round(account, only_unsent=only_unsent)
        sent = len(result["sent"])
        failed = len(result["failed"])
        missing = len(result["notFound"])
        # 一个都没发出去还显示绿勾会骗人，所以直接当失败报出来
        if not sent and (failed or missing):
            channel = str(store.load_config().get("sendChannel") or "webchat")
            if channel == "creator":
                why = "（好友列表这次只加载出前面几个人，抖音刷太频繁会这样，过几分钟再试）"
            else:
                why = "（这些人不在最近会话列表里、搜索也搜不到；确认名字和抖音里显示的完全一样）"
            reasons = []
            if missing:
                reasons.append(f"{missing} 个没找到：{'、'.join(result['notFound'])}{why}")
            if failed:
                reasons.append(f"{failed} 个发送失败：{'、'.join(result['failed'])}")
            raise RuntimeError("一条都没发出去 —— " + "；".join(reasons))
        return f"成功 {sent}，失败 {failed}，没找到 {missing}，跳过 {len(result['skipped'])}"

    try:
        jobs.start(f"发送一轮（{account['name']}）", work)
    except jobs.Busy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@app.exception_handler(RuntimeError)
async def runtime_error_handler(request: Request, exc: RuntimeError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


def run(host: str = "127.0.0.1", port: int = 8787) -> None:
    import uvicorn

    logbus.log(f"网页控制台启动：http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")

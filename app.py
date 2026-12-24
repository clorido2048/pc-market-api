"""app.py — MVP 第①步：服务端鉴权 API
用户表 PBKDF2 哈希、sessions 表 HttpOnly Cookie 会话、三层权限依赖。
踩坑规避（来自制作思路第 7 节）：
  - 中间件在响应发出前显式 commit，不用「依赖退出时提交」承担写入可见性
  - SQLite check_same_thread=False + WAL + timeout=15
"""
import time, secrets, json, os, uuid, asyncio
from fastapi import FastAPI, Request, Response, Depends, HTTPException, File, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import db

app = FastAPI(title="刘转小站 MVP")
db.init_db()  # 幂等建表 + 种子数据，部署后无需手工初始化

# GitHub Pages 前端跨域访问（必须 allow_credentials，HttpOnly Cookie 才能带上）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://clorido2048.github.io", "http://localhost:8000", "http://127.0.0.1:8000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── 私信实时推送（SSE）────────────────────────────────────────────
# 单实例进程内订阅表；前端另有 4 秒轮询兜底，兼容代理缓冲或断线重连
SSE_QUEUES = {}   # user_id -> set[asyncio.Queue]
MAIN_LOOP = None


# ── 聊天记录保留策略：服务端只留最近 N 天，更早的由用户浏览器本地保存 ──
# 可用环境变量覆盖：MSG_RETENTION_DAYS=7（0 表示永不清理）、MSG_CLEAN_INTERVAL=3600（清理间隔秒）
MSG_RETENTION_DAYS = int(os.environ.get("MSG_RETENTION_DAYS", "7") or 0)
MSG_CLEAN_INTERVAL = max(60, int(os.environ.get("MSG_CLEAN_INTERVAL", "3600") or 3600))


def purge_old_messages() -> int:
    """删除超过保留期的聊天消息；会话与用户本地缓存不受影响"""
    if MSG_RETENTION_DAYS <= 0:
        return 0
    cutoff = int(time.time()) - MSG_RETENTION_DAYS * 86400
    conn = db.connect()
    try:
        cur = conn.execute("DELETE FROM messages WHERE created_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


async def _cleanup_messages_loop():
    """启动时清一次，之后按间隔定期清理过期消息"""
    while True:
        try:
            n = await asyncio.to_thread(purge_old_messages)
            if n:
                print(f"[cleanup] 已清理 {n} 条过期聊天消息（服务端保留 {MSG_RETENTION_DAYS} 天）")
        except Exception as e:  # noqa: BLE001
            print(f"[cleanup] 清理失败：{e}")
        await asyncio.sleep(MSG_CLEAN_INTERVAL)


@app.on_event("startup")
async def _capture_main_loop():
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()
    if MSG_RETENTION_DAYS > 0:
        asyncio.create_task(_cleanup_messages_loop())


def publish_event(user_ids, payload):
    """线程安全地向指定在线用户推送事件（同步路由运行在线程池）"""
    if not MAIN_LOOP or MAIN_LOOP.is_closed():
        return
    for uid in set(user_ids):
        for q in list(SSE_QUEUES.get(uid, ())):
            MAIN_LOOP.call_soon_threadsafe(q.put_nowait, payload)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 与 db.py 保持一致：DATA_DIR 指向持久卷，图片也放进卷里，重新部署不会丢
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(UPLOAD_DIR, exist_ok=True)
UPLOAD_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
UPLOAD_MAX = 5 * 1024 * 1024

SESSION_COOKIE = "sid"
SESSION_TTL = 7 * 24 * 3600

# 自动分类词典：强词（高置信）优先于泛词，避免「天选4 游戏本 RTX4060」误判为显卡
CAT_HIGHEST = [
    ("笔电", ["笔记本", "游戏本", "macbook", "thinkpad", "天选", "拯救者", "轻薄本", "y9000", "笔电"]),
]
CAT_STRONG = [
    ("显卡", ["rtx", "gtx", "rx ", "radeon", "显卡", "4060", "4070", "4080", "4090", "3070", "3080", "3060", "gpu"]),
    ("主板", ["主板", "b660", "b760", "z790", "x670", "matx", "atx板"]),
    ("内存条", ["内存条", "ddr4", "ddr5", "内存"]),
    ("硬盘", ["硬盘", "固态", "ssd", "nvme", "机械盘", "hdd"]),
    ("电源", ["电源", "w金牌", "w铜牌", "全模组", "半模组"]),
    ("机箱", ["机箱", "海景房", "侧透"]),
    ("散热器", ["散热器", "水冷", "风冷", "散热"]),
    ("显示器", ["显示器", "屏幕", "2k屏", "4k屏", "高刷"]),
    ("键盘", ["键盘", "机械键盘", "键帽"]),
    ("鼠标", ["鼠标", "gpw", "电竞鼠"]),
]
CAT_WEAK = [
    ("显卡", ["ti", "super", "显存"]),
    ("笔电", ["i7", "i9", "r7", "r9", "16g/512g", "轻薄本"]),
    ("主板", ["m2", "pcie"]),
    ("内存条", ["3200", "3600", "6000", "16g×2"]),
    ("硬盘", ["1t", "2t", "512g", "m.2"]),
    ("电源", ["650w", "750w", "850w", "1000w"]),
    ("显示器", ["27寸", "24寸", "144hz", "165hz"]),
]


def auto_cat(*texts) -> str:
    """按名称/型号/描述推断分类；强词优先，泛词兜底，均无则未分类"""
    s = " ".join(str(t or "").lower() for t in texts)
    for words in (CAT_HIGHEST, CAT_STRONG, CAT_WEAK):
        for cat, keys in words:
            if any(k in s for k in keys):
                return cat
    return "未分类"


@app.middleware("http")
async def commit_before_response(request: Request, call_next):
    """响应发出前提交事务并关闭连接（依赖清理早于中间件，勿在依赖里 close）"""
    response = await call_next(request)
    conn = getattr(request.state, "db", None)
    if conn is not None:
        try:
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            conn.close()
    return response


def get_db(request: Request):
    conn = db.connect()
    request.state.db = conn
    yield conn


def current_user(request: Request, conn=Depends(get_db)):
    """optional_user：读公开数据可匿名；未登录返回 None"""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    row = conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id"
        " WHERE s.token=? AND s.expires_at>?",
        (token, int(time.time())),
    ).fetchone()
    return row


def require_user(request: Request, conn=Depends(get_db)):
    u = current_user(request, conn)
    if not u:
        raise HTTPException(401, "未登录")
    return u


def require_admin(request: Request, conn=Depends(get_db)):
    u = require_user(request, conn)
    if not u["is_admin"]:
        raise HTTPException(403, "需要管理员权限")
    return u


@app.get("/api/events")
async def sse_events(request: Request, u=Depends(require_user)):
    """Server-Sent Events：新消息/新会话即时通知在线用户"""
    q = asyncio.Queue()
    SSE_QUEUES.setdefault(u["id"], set()).add(q)

    async def stream():
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15)
                    yield "event: message\ndata: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            SSE_QUEUES.get(u["id"], set()).discard(q)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def start_session(conn, user_id: int, response: Response):
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)",
        (token, user_id, int(time.time()) + SESSION_TTL),
    )
    # GitHub Pages(github.io) 与后端(railway.app) 属跨站，必须 SameSite=None; Secure
    # 本地 HTTP 调试可设 COOKIE_SECURE=0 回退 lax
    secure = os.environ.get("COOKIE_SECURE", "1") != "0"
    response.set_cookie(SESSION_COOKIE, token, httponly=True,
                        samesite="none" if secure else "lax",
                        secure=secure, max_age=SESSION_TTL, path="/")


def user_dict(u) -> dict:
    return {"id": u["id"], "uid": u["uid"], "phone": u["phone"], "nick": u["nick"],
            "balance": u["balance"], "is_admin": bool(u["is_admin"])}


# ── 鉴权与账户 ──
class RegisterIn(BaseModel):
    phone: str = Field(pattern=r"^1[3-9]\d{9}$")
    pwd: str = Field(min_length=6)
    pwd2: str | None = None
    nick: str | None = Field(default=None, max_length=12)


class LoginIn(BaseModel):
    phone: str = Field(pattern=r"^1[3-9]\d{9}$")
    pwd: str


class NickIn(BaseModel):
    nick: str = Field(min_length=1, max_length=12)


class TopupIn(BaseModel):
    amount: float = Field(gt=0, le=100000)


@app.post("/api/auth/register")
def register(body: RegisterIn, request: Request, response: Response,
              conn=Depends(get_db)):
    if body.pwd2 is not None and body.pwd2 != body.pwd:
        raise HTTPException(400, "两次密码不一致")
    if conn.execute("SELECT 1 FROM users WHERE phone=?", (body.phone,)).fetchone():
        raise HTTPException(409, "该手机号已注册，直接登录")
    h, s = db.hash_pwd(body.pwd)
    cur = conn.execute(
        "INSERT INTO users(uid,phone,pwd_hash,salt,nick,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (db.gen_uid(), body.phone, h, s, body.nick or f"用户{body.phone[-4:]}",
         int(time.time())),
    )
    uid = cur.lastrowid
    start_session(conn, uid, response)
    row = conn.execute("SELECT uid FROM users WHERE id=?", (uid,)).fetchone()
    return {"ok": True, "uid": row["uid"]}


@app.post("/api/auth/login")
def login(body: LoginIn, request: Request, response: Response,
          conn=Depends(get_db)):
    u = conn.execute("SELECT * FROM users WHERE phone=?", (body.phone,)).fetchone()
    if not u:
        raise HTTPException(401, "手机号或密码错误")
    h, s = db.hash_pwd(body.pwd, u["salt"])
    if not secrets.compare_digest(h, u["pwd_hash"]):
        raise HTTPException(401, "手机号或密码错误")
    start_session(conn, u["id"], response)
    return {"ok": True, "uid": u["id"]}


@app.post("/api/auth/logout")
def logout(request: Request, conn=Depends(get_db)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))
    return {"ok": True}


@app.get("/api/me")
def me(u=Depends(require_user)):
    return user_dict(u)


@app.patch("/api/me/nick")
def change_nick(body: NickIn, u=Depends(require_user), conn=Depends(get_db)):
    """昵称 30 天冷却（原型写死的文案，这里真正实现）"""
    now = int(time.time())
    if u["nick_at"] and now - u["nick_at"] < 30 * 86400:
        raise HTTPException(429, "昵称 30 天内只能修改一次")
    conn.execute("UPDATE users SET nick=?, nick_at=? WHERE id=?",
                 (body.nick, now, u["id"]))
    return {"ok": True, "nick": body.nick}


@app.post("/api/wallet/topup")
def topup(body: TopupIn, u=Depends(require_user), conn=Depends(get_db)):
    """虚拟钱包模拟充值（MVP 上线后接微信/支付宝）"""
    conn.execute("UPDATE users SET balance=balance+? WHERE id=?", (body.amount, u["id"]))
    row = conn.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()
    return {"ok": True, "balance": row["balance"]}


# ── 商品（发布 / 编辑 / 上下架 / 删除 / 图片上传 / 收藏 / 历史） ──
def item_dict(r) -> dict:
    """统一商品序列化：补 seller.id 供前端过滤「我的发布」与卖家档案"""
    imgs = r["imgs"]
    try:
        imgs = json.loads(imgs) if isinstance(imgs, str) else (imgs or [])
    except Exception:
        imgs = []
    return {"id": r["id"], "name": r["name"], "model": r["model"], "cond": r["cond"],
            "cat": r["cat"], "price": r["price"], "desc": r["desc"], "imgs": imgs,
            "status": r["status"], "views": r["views"], "seller_id": r["seller_id"],
            "seller": {"id": r["seller_id"], "uid": r["s_uid"], "nick": r["s_nick"]}
            if r["s_uid"] else None}


ITEM_SELECT = ("SELECT i.*, u.uid AS s_uid, u.nick AS s_nick FROM items i"
               " LEFT JOIN users u ON u.id=i.seller_id")


def parse_imgs(imgs) -> list[str]:
    """只允许站内上传路径或 http(s) 链接，避免 javascript: 等危险协议"""
    if imgs is None:
        return []
    if isinstance(imgs, str):
        try:
            imgs = json.loads(imgs)
        except Exception:
            imgs = [imgs]
    if not isinstance(imgs, list):
        raise HTTPException(400, "图片格式不正确")
    out = []
    for u in imgs[:9]:
        if not isinstance(u, str):
            continue
        if not (u.startswith("/uploads/") or u.startswith("https://") or u.startswith("http://")):
            raise HTTPException(400, "图片地址不合法")
        out.append(u)
    return out


class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    model: str | None = Field(default=None, max_length=60)
    cond: str = "轻微使用痕迹"
    cat: str | None = None
    price: float = Field(ge=0)
    desc: str | None = Field(default=None, max_length=500)
    imgs: list[str] | None = None


class ItemPatchIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    model: str | None = None
    cond: str | None = None
    cat: str | None = None
    price: float | None = Field(default=None, ge=0)
    desc: str | None = None
    imgs: list[str] | None = None


@app.post("/api/items/upload")
def upload_image(u=Depends(require_user), file: UploadFile = File(...)):
    """图片上传：登录可传，白名单扩展名 + 5MB 限制 + 文件头校验"""
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in UPLOAD_EXTS:
        raise HTTPException(400, "仅支持 PNG/JPG/WEBP/GIF 图片")
    data = file.file.read(UPLOAD_MAX + 1)
    if len(data) > UPLOAD_MAX:
        raise HTTPException(400, "图片不能超过 5MB")
    magic = {
        ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff",
        ".jpeg": b"\xff\xd8\xff", ".gif": b"GIF8", ".webp": b"RIFF",
    }[ext]
    if not data.startswith(magic):
        raise HTTPException(400, "文件内容不是有效图片")
    name = uuid.uuid4().hex + ext
    with open(os.path.join(UPLOAD_DIR, name), "wb") as f:
        f.write(data)
    return {"ok": True, "url": "/uploads/" + name}


@app.post("/api/items")
def publish_item(body: ItemIn, u=Depends(require_user), conn=Depends(get_db)):
    """发布商品：未指定分类时按名称/型号/描述自动分类"""
    cat = body.cat or auto_cat(body.name, body.model, body.desc)
    imgs = parse_imgs(body.imgs)
    cur = conn.execute(
        "INSERT INTO items(seller_id,name,model,cond,cat,price,desc,imgs,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (u["id"], body.name, body.model, body.cond, cat, body.price, body.desc,
         json.dumps(imgs, ensure_ascii=False), int(time.time())))
    return {"ok": True, "id": cur.lastrowid, "cat": cat}


@app.get("/api/items")
def list_items(keyword: str = "", mine: int = 0, u=Depends(current_user), conn=Depends(get_db)):
    """公开列表：在售商品；mine=1 时返回当前用户全部商品（含下架）供管理"""
    sql = ITEM_SELECT + " WHERE "
    args = []
    if mine:
        if not u:
            raise HTTPException(401, "未登录")
        sql += "i.seller_id=?"
        args.append(u["id"])
    else:
        sql += "i.status='on'"
    if keyword:
        sql += " AND (i.name||i.model||i.desc) LIKE ?"
        args.append(f"%{keyword}%")
    sql += " ORDER BY i.id DESC" if mine else " ORDER BY i.id DESC"
    rows = conn.execute(sql, args).fetchall()
    return {"items": [item_dict(r) for r in rows]}


@app.get("/api/items/{item_id}")
def get_item(item_id: int, request: Request, conn=Depends(get_db)):
    u = current_user(request, conn)
    row = conn.execute(ITEM_SELECT + " WHERE i.id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "商品不存在")
    # 下架商品仅作者与管理员可访问，匿名/他人一律 404
    if row["status"] != "on" and (not u or (row["seller_id"] != u["id"] and not u["is_admin"])):
        raise HTTPException(404, "商品已下架")
    conn.execute("UPDATE items SET views=views+1 WHERE id=?", (item_id,))
    return item_dict(row)


@app.patch("/api/items/{item_id}")
def patch_item(item_id: int, body: ItemPatchIn, u=Depends(require_user), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "商品不存在")
    if row["seller_id"] != u["id"]:
        raise HTTPException(403, "只能编辑自己发布的商品")
    fields = {}
    for k in ("name", "model", "cond", "cat", "price", "desc"):
        v = getattr(body, k)
        if v is not None:
            fields[k] = v
    if body.imgs is not None:
        fields["imgs"] = json.dumps(parse_imgs(body.imgs), ensure_ascii=False)
    if fields:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE items SET {sets} WHERE id=?", (*fields.values(), item_id))
    return {"ok": True, "id": item_id}


@app.post("/api/items/{item_id}/toggle")
def toggle_item(item_id: int, u=Depends(require_user), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "商品不存在")
    if row["seller_id"] != u["id"]:
        raise HTTPException(403, "只能上下架自己发布的商品")
    status = "off" if row["status"] == "on" else "on"
    conn.execute("UPDATE items SET status=? WHERE id=?", (status, item_id))
    return {"ok": True, "status": status}


@app.delete("/api/items/{item_id}")
def delete_item(item_id: int, u=Depends(require_user), conn=Depends(get_db)):
    row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "商品不存在")
    if row["seller_id"] != u["id"]:
        raise HTTPException(403, "只能删除自己发布的商品")
    if conn.execute("SELECT 1 FROM orders WHERE item_id=? LIMIT 1", (item_id,)).fetchone():
        raise HTTPException(409, "该商品存在交易订单，不能删除")
    conn.execute("DELETE FROM favorites WHERE item_id=?", (item_id,))
    conn.execute("DELETE FROM histories WHERE item_id=?", (item_id,))
    conn.execute("DELETE FROM items WHERE id=?", (item_id,))
    return {"ok": True}


@app.get("/api/favorites")
def list_favorites(u=Depends(require_user), conn=Depends(get_db)):
    rows = conn.execute(
        ITEM_SELECT + " JOIN favorites f ON f.item_id=i.id AND f.user_id=?"
        " ORDER BY f.created_at DESC",
        (u["id"],)).fetchall()
    return {"items": [item_dict(r) for r in rows]}


@app.post("/api/favorites/{item_id}")
def add_favorite(item_id: int, u=Depends(require_user), conn=Depends(get_db)):
    if not conn.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
        raise HTTPException(404, "商品不存在")
    conn.execute("INSERT OR IGNORE INTO favorites(user_id,item_id,created_at) VALUES(?,?,?)",
                 (u["id"], item_id, int(time.time())))
    return {"ok": True}


@app.delete("/api/favorites/{item_id}")
def del_favorite(item_id: int, u=Depends(require_user), conn=Depends(get_db)):
    conn.execute("DELETE FROM favorites WHERE user_id=? AND item_id=?", (u["id"], item_id))
    return {"ok": True}


@app.get("/api/history")
def list_history(u=Depends(require_user), conn=Depends(get_db)):
    rows = conn.execute(
        ITEM_SELECT + " JOIN histories h ON h.item_id=i.id AND h.user_id=?"
        " ORDER BY h.created_at DESC LIMIT 30",
        (u["id"],)).fetchall()
    return {"items": [item_dict(r) for r in rows]}


@app.api_route("/api/history/{item_id}", methods=["GET", "POST"])
def add_history(item_id: int, u=Depends(require_user), conn=Depends(get_db)):
    if not conn.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
        raise HTTPException(404, "商品不存在")
    conn.execute(
        "INSERT INTO histories(user_id,item_id,created_at) VALUES(?,?,?)"
        " ON CONFLICT(user_id,item_id) DO UPDATE SET created_at=excluded.created_at",
        (u["id"], item_id, int(time.time())))
    return {"ok": True}


# ── 私信会话（第②步：越权是第一优先级） ──
class ConvOpenIn(BaseModel):
    item_id: int


class MsgIn(BaseModel):
    content: str = Field(min_length=1, max_length=500)


def conv_participant(conn, conv_id: int, user_id: int):
    """越权校验：当前用户必须是该会话的 buyer 或 seller，否则 None"""
    return conn.execute(
        "SELECT 1 FROM conversations WHERE id=? AND (buyer_id=? OR seller_id=?)",
        (conv_id, user_id, user_id)).fetchone()


@app.post("/api/conversations")
def open_conversation(body: ConvOpenIn, u=Depends(require_user), conn=Depends(get_db)):
    """联系卖家：同一买家对同一商品只生成一条会话（UNIQUE 约束）"""
    item = conn.execute("SELECT * FROM items WHERE id=?", (body.item_id,)).fetchone()
    if not item:
        raise HTTPException(404, "商品不存在")
    if item["seller_id"] == u["id"]:
        raise HTTPException(400, "不能和自己发布的商品开聊")
    buyer_id, seller_id = u["id"], item["seller_id"]
    existing = conn.execute(
        "SELECT * FROM conversations WHERE item_id=? AND buyer_id=? AND seller_id=?",
        (body.item_id, buyer_id, seller_id)).fetchone()
    if existing:
        return {"ok": True, "conversation": conv_dict(existing, conn), "reused": True}
    cur = conn.execute(
        "INSERT INTO conversations(item_id,buyer_id,seller_id,created_at) VALUES(?,?,?,?)",
        (body.item_id, buyer_id, seller_id, int(time.time())))
    conv = conn.execute("SELECT * FROM conversations WHERE id=?", (cur.lastrowid,)).fetchone()
    conn.commit()
    publish_event([seller_id], {"type": "new_conversation", "conv_id": conv["id"],
                                "item_id": body.item_id})
    return {"ok": True, "conversation": conv_dict(conv, conn), "reused": False}


@app.get("/api/conversations")
def list_conversations(u=Depends(require_user), conn=Depends(get_db)):
    """我的会话列表 + 未读角标（他人发给我的、read_at IS NULL）"""
    rows = conn.execute(
        "SELECT c.*, i.name AS item_name, i.price AS item_price, seller.nick AS seller_nick,"
        " buyer.nick AS buyer_nick,"
        " (SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id"
        "   AND m.sender_id!=? AND m.read_at IS NULL) AS unread,"
        " (SELECT m.content FROM messages m WHERE m.conversation_id=c.id"
        "   ORDER BY m.id DESC LIMIT 1) AS last_message,"
        " (SELECT m.created_at FROM messages m WHERE m.conversation_id=c.id"
        "   ORDER BY m.id DESC LIMIT 1) AS last_at"
        " FROM conversations c"
        " JOIN items i ON i.id=c.item_id"
        " JOIN users seller ON seller.id=c.seller_id"
        " JOIN users buyer ON buyer.id=c.buyer_id"
        " WHERE c.buyer_id=? OR c.seller_id=?"
        " ORDER BY COALESCE(last_at, c.created_at) DESC, c.id DESC",
        (u["id"], u["id"], u["id"])).fetchall()
    return {"conversations": [{
        "id": r["id"], "item_id": r["item_id"], "item_name": r["item_name"],
        "item_price": r["item_price"], "seller_nick": r["seller_nick"],
        "buyer_nick": r["buyer_nick"], "unread": r["unread"],
        "last_message": r["last_message"] or "", "last_at": r["last_at"]} for r in rows]}


@app.get("/api/conversations/{conv_id}/messages")
def get_messages(conv_id: int, u=Depends(require_user), conn=Depends(get_db)):
    if not conv_participant(conn, conv_id, u["id"]):
        raise HTTPException(403, "无权访问该会话")
    rows = conn.execute(
        "SELECT m.*, sender.nick AS sender_nick FROM messages m"
        " JOIN users sender ON sender.id=m.sender_id"
        " WHERE m.conversation_id=? ORDER BY m.id", (conv_id,)).fetchall()
    return {"messages": [{"id": r["id"], "sender_id": r["sender_id"],
                          "sender_nick": r["sender_nick"], "content": r["content"],
                          "kind": r["kind"], "read_at": r["read_at"],
                          "created_at": r["created_at"]} for r in rows]}


@app.get("/api/chat/retention")
def chat_retention(u=Depends(require_user)):
    """告诉前端服务端保留天数，用于提示与本地缓存策略"""
    return {"days": MSG_RETENTION_DAYS}


@app.post("/api/conversations/{conv_id}/messages")
def send_message(conv_id: int, body: MsgIn, u=Depends(require_user), conn=Depends(get_db)):
    if not conv_participant(conn, conv_id, u["id"]):
        raise HTTPException(403, "无权访问该会话")
    cur = conn.execute(
        "INSERT INTO messages(conversation_id,sender_id,content,kind,created_at)"
        " VALUES(?,?,?,?,?)",
        (conv_id, u["id"], body.content, "text", int(time.time())))
    conv = conn.execute("SELECT buyer_id, seller_id FROM conversations WHERE id=?",
                        (conv_id,)).fetchone()
    conn.commit()
    # 实时通知买卖双方：对方刷新消息，未读角标也同步更新
    publish_event([conv["buyer_id"], conv["seller_id"]],
                  {"type": "new_message", "conv_id": conv_id,
                   "msg_id": cur.lastrowid, "sender_id": u["id"]})
    return {"ok": True, "id": cur.lastrowid}


@app.post("/api/conversations/{conv_id}/read")
def mark_read(conv_id: int, u=Depends(require_user), conn=Depends(get_db)):
    """标记对方发我的消息为已读"""
    if not conv_participant(conn, conv_id, u["id"]):
        raise HTTPException(403, "无权访问该会话")
    conn.execute(
        "UPDATE messages SET read_at=? WHERE conversation_id=? AND sender_id!=? AND read_at IS NULL",
        (int(time.time()), conv_id, u["id"]))
    return {"ok": True}


def conv_dict(r, conn) -> dict:
    item = conn.execute("SELECT name FROM items WHERE id=?", (r["item_id"],)).fetchone()
    return {"id": r["id"], "item_id": r["item_id"], "item_name": item["name"] if item else "",
            "buyer_id": r["buyer_id"], "seller_id": r["seller_id"],
            "created_at": r["created_at"]}


# ── 订单 + 支付担保（第③步：状态机 + 资金流水） ──
ORDER_ACTIVE = ("pending_pay", "pending_ship", "pending_receive")


def order_dict(r, conn) -> dict:
    buyer = conn.execute("SELECT nick FROM users WHERE id=?", (r["buyer_id"],)).fetchone()
    seller = conn.execute("SELECT nick FROM users WHERE id=?", (r["seller_id"],)).fetchone()
    escrow = conn.execute(
        "SELECT SUM(CASE direction WHEN 'in' THEN amount WHEN 'out' THEN -amount"
        " WHEN 'refund' THEN -amount ELSE 0 END) AS net"
        " FROM escrow_ledger WHERE order_id=?", (r["id"],)).fetchone()
    return {"id": r["id"], "item_id": r["item_id"], "item_name": r["item_name"],
            "price": r["price"], "status": r["status"], "carrier": r["carrier"],
            "tracking_no": r["tracking_no"], "paid_at": r["paid_at"],
            "shipped_at": r["shipped_at"], "completed_at": r["completed_at"],
            "created_at": r["created_at"],
            "buyer_nick": buyer["nick"] if buyer else None,
            "seller_nick": seller["nick"] if seller else None,
            "escrow_net": escrow["net"] if escrow["net"] is not None else 0}


class OrderIn(BaseModel):
    item_id: int


class ShipIn(BaseModel):
    carrier: str = Field(min_length=1, max_length=20)
    tracking_no: str = Field(min_length=1, max_length=40)


def get_order(conn, oid: int):
    return conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()


def auto_confirm_if_expired(conn, o) -> dict | None:
    """超时兜底：发货满 7 天未确认 → 自动完成并放款（查询订单时惰性触发）"""
    if o["status"] == "pending_receive" and o["shipped_at"] \
            and int(time.time()) - o["shipped_at"] > 7 * 86400:
        cur = conn.execute(
            "UPDATE orders SET status='completed', completed_at=? WHERE id=? AND status='pending_receive'",
            (int(time.time()), o["id"]))
        if cur.rowcount == 1:
            conn.execute(
                "INSERT INTO escrow_ledger(order_id,user_id,amount,direction,note,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (o["id"], o["seller_id"], o["price"], "out", "超时自动确认放款", int(time.time())))
            conn.execute("UPDATE users SET balance=balance+? WHERE id=?",
                         (o["price"], o["seller_id"]))  # 放款进卖家钱包
            return order_dict(get_order(conn, o["id"]), conn)
    return None


@app.post("/api/orders")
def create_order(body: OrderIn, u=Depends(require_user), conn=Depends(get_db)):
    """下单三道锁：商品必须在售、禁止购买自己发布的商品、
    同一商品不允许存在进行中订单（防重复占单）"""
    item = conn.execute("SELECT * FROM items WHERE id=?", (body.item_id,)).fetchone()
    if not item:
        raise HTTPException(404, "商品不存在")
    if item["status"] != "on":
        raise HTTPException(409, "商品已下架")
    if item["seller_id"] == u["id"]:
        raise HTTPException(400, "不能购买自己发布的商品")
    dup = conn.execute(
        "SELECT 1 FROM orders WHERE item_id=? AND status IN ('pending_pay','pending_ship','pending_receive')",
        (body.item_id,)).fetchone()
    if dup:
        raise HTTPException(409, "该商品已有进行中订单")
    cur = conn.execute(
        "INSERT INTO orders(item_id,buyer_id,seller_id,item_name,price,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (body.item_id, u["id"], item["seller_id"], item["name"], item["price"], int(time.time())))
    return {"ok": True, "order": order_dict(get_order(conn, cur.lastrowid), conn)}


@app.get("/api/orders")
def list_orders(role: str = "all", u=Depends(require_user), conn=Depends(get_db)):
    """订单中心：按买家/卖家/全部筛选"""
    if role == "buyer":
        rows = conn.execute("SELECT * FROM orders WHERE buyer_id=? ORDER BY id DESC",
                            (u["id"],)).fetchall()
    elif role == "seller":
        rows = conn.execute("SELECT * FROM orders WHERE seller_id=? ORDER BY id DESC",
                            (u["id"],)).fetchall()
    else:
        cond = "(buyer_id=? OR seller_id=?)"
        rows = conn.execute(f"SELECT * FROM orders WHERE {cond} ORDER BY id DESC",
                            (u["id"], u["id"])).fetchall()
    return {"orders": [order_dict(r, conn) for r in rows]}


@app.get("/api/orders/{oid}")
def get_order_api(oid: int, u=Depends(require_user), conn=Depends(get_db)):
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["buyer_id"] != u["id"] and o["seller_id"] != u["id"] and not u["is_admin"]:
        raise HTTPException(403, "无权查看他人订单")
    out = auto_confirm_if_expired(conn, o)
    if out:
        return {"order": out, "auto_confirmed": True}
    return {"order": order_dict(o, conn)}


@app.post("/api/orders/{oid}/pay")
def pay_order(oid: int, u=Depends(require_user), conn=Depends(get_db)):
    """支付：条件更新 + rowcount 校验防并发重复扣款；余额不足明确报错"""
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["buyer_id"] != u["id"]:
        raise HTTPException(403, "只有买家能付款")
    cur = conn.execute(
        "UPDATE orders SET status='pending_ship', paid_at=? WHERE id=? AND status='pending_pay'",
        (int(time.time()), oid))
    if cur.rowcount != 1:
        raise HTTPException(409, "订单状态已变化，不能重复支付")
    bal = conn.execute("SELECT balance FROM users WHERE id=?", (u["id"],)).fetchone()
    if bal["balance"] < o["price"]:
        # 回滚状态
        conn.execute("UPDATE orders SET status='pending_pay', paid_at=NULL WHERE id=?", (oid,))
        raise HTTPException(402, f"余额不足（当前 {bal['balance']}，需 {o['price']}），请先充值")
    conn.execute("UPDATE users SET balance=balance-? WHERE id=?", (o["price"], u["id"]))
    conn.execute(
        "INSERT INTO escrow_ledger(order_id,user_id,amount,direction,note,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (oid, u["id"], o["price"], "in", "买家付款进入平台托管", int(time.time())))
    return {"ok": True, "order": order_dict(get_order(conn, oid), conn)}


@app.post("/api/orders/{oid}/ship")
def ship_order(oid: int, body: ShipIn, u=Depends(require_user), conn=Depends(get_db)):
    """卖家发货：必填快递公司与运单号 → pending_receive"""
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["seller_id"] != u["id"]:
        raise HTTPException(403, "只有卖家能发货")
    if o["status"] != "pending_ship":
        raise HTTPException(409, f"当前状态 {o['status']} 不能发货")
    conn.execute(
        "UPDATE orders SET status='pending_receive', carrier=?, tracking_no=?, shipped_at=?"
        " WHERE id=? AND status='pending_ship'",
        (body.carrier, body.tracking_no, int(time.time()), oid))
    return {"ok": True, "order": order_dict(get_order(conn, oid), conn)}


@app.post("/api/orders/{oid}/confirm")
def confirm_order(oid: int, u=Depends(require_user), conn=Depends(get_db)):
    """买家确认收货 → completed，记 out 流水放款给卖家"""
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["buyer_id"] != u["id"]:
        raise HTTPException(403, "只有买家能确认收货")
    if o["status"] != "pending_receive":
        raise HTTPException(409, f"当前状态 {o['status']} 不能确认收货")
    now = int(time.time())
    cur = conn.execute(
        "UPDATE orders SET status='completed', completed_at=? WHERE id=? AND status='pending_receive'",
        (now, oid))
    if cur.rowcount != 1:
        raise HTTPException(409, "订单状态已变化")
    conn.execute(
        "INSERT INTO escrow_ledger(order_id,user_id,amount,direction,note,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (oid, o["seller_id"], o["price"], "out", "确认收货放款给卖家", now))
    conn.execute("UPDATE users SET balance=balance+? WHERE id=?",
                 (o["price"], o["seller_id"]))  # 托管款放款进卖家钱包
    conn.execute("UPDATE items SET status='off' WHERE id=?", (o["item_id"],))
    return {"ok": True, "order": order_dict(get_order(conn, oid), conn)}


@app.post("/api/orders/{oid}/cancel")
def cancel_order(oid: int, u=Depends(require_user), conn=Depends(get_db)):
    """取消：未付款直接关单；已付款（待发货）原路退款回买家"""
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["buyer_id"] != u["id"] and o["seller_id"] != u["id"]:
        raise HTTPException(403, "买卖双方才能取消")
    if o["status"] not in ("pending_pay", "pending_ship"):
        raise HTTPException(409, f"当前状态 {o['status']} 不能取消")
    cur = conn.execute(
        "UPDATE orders SET status='cancelled', closed_at=? WHERE id=? AND status IN ('pending_pay','pending_ship')",
        (int(time.time()), oid))
    if cur.rowcount != 1:
        raise HTTPException(409, "订单状态已变化")
    if o["status"] == "pending_ship":
        # 已付款：记 refund 流水 + 买家余额恢复（托管公式含 refund 方向）
        conn.execute("UPDATE users SET balance=balance+? WHERE id=?",
                     (o["price"], o["buyer_id"]))
        conn.execute(
            "INSERT INTO escrow_ledger(order_id,user_id,amount,direction,note,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (oid, o["buyer_id"], o["price"], "refund", "取消订单原路退回买家",
             int(time.time())))
    return {"ok": True, "order": order_dict(get_order(conn, oid), conn)}


@app.get("/api/orders/{oid}/tracking")
def order_tracking(oid: int, u=Depends(require_user), conn=Depends(get_db)):
    """物流轨迹：按发货时间生成「已揽收 → 运输中 → 派送中 → 已签收」模拟节点
    （接口预留真实快递查询替换点；已完成订单显示到已签收）"""
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["buyer_id"] != u["id"] and o["seller_id"] != u["id"]:
        raise HTTPException(403, "只有买卖双方能查看物流")
    if o["status"] in ("pending_pay", "cancelled"):
        raise HTTPException(409, "订单尚未发货")
    out = auto_confirm_if_expired(conn, o)
    if out:
        o = out
    nodes = []
    base = o["shipped_at"] or o["created_at"]
    # 模拟轨迹：已揽收 → 运输中 → 派送中 → 已签收（按发货时间推算）
    plan = [("已揽收", 0), ("运输中", 2 * 3600), ("派送中", 24 * 3600),
            ("已签收", 48 * 3600)]
    for label, offset in plan:
        at = base + offset
        if o["status"] == "completed" or (label != "已签收" and at <= int(time.time())):
            nodes.append({"label": label, "at": at, "done": label != "已签收"
                         or o["status"] == "completed"})
    return {"order_id": oid, "status": o["status"], "carrier": o["carrier"],
            "tracking_no": o["tracking_no"], "nodes": nodes}


# ── 评价 / 信用 / 举报（第⑤步） ──
class ReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    content: str | None = Field(default=None, max_length=200)


@app.post("/api/orders/{oid}/review")
def review_order(oid: int, body: ReviewIn, u=Depends(require_user), conn=Depends(get_db)):
    """评价：仅已完成订单的买家可提交，order_id UNIQUE 防重复评价"""
    o = get_order(conn, oid)
    if not o:
        raise HTTPException(404, "订单不存在")
    if o["buyer_id"] != u["id"]:
        raise HTTPException(403, "只有买家能评价该订单")
    if o["status"] != "completed":
        raise HTTPException(409, f"订单状态 {o['status']}，仅已完成订单可评价")
    if conn.execute("SELECT 1 FROM reviews WHERE order_id=?", (oid,)).fetchone():
        raise HTTPException(409, "该订单已评价过")
    conn.execute(
        "INSERT INTO reviews(order_id,reviewer_id,rating,content,created_at)"
        " VALUES(?,?,?,?,?)",
        (oid, u["id"], body.rating, body.content, int(time.time())))
    return {"ok": True, "rating": body.rating}


@app.get("/api/users/{user_id}/profile")
def seller_profile(user_id: int, conn=Depends(get_db)):
    """公开卖家档案：信用分实时聚合 = AVG(rating)×20（不存死值）"""
    u = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not u:
        raise HTTPException(404, "用户不存在")
    agg = conn.execute(
        "SELECT COUNT(*) AS n, AVG(rating) AS avg,"
        " SUM(CASE WHEN rating>=4 THEN 1 ELSE 0 END) AS good"
        " FROM reviews r JOIN orders o ON o.id=r.order_id WHERE o.seller_id=?",
        (user_id,)).fetchone()
    deals = conn.execute(
        "SELECT COUNT(*) AS n FROM orders WHERE seller_id=? AND status='completed'",
        (user_id,)).fetchone()
    n = agg["n"] or 0
    return {"uid": u["uid"], "nick": u["nick"],
            "credit_score": round((agg["avg"] or 0) * 20, 1),
            "good_rate": round((agg["good"] or 0) / n * 100) if n else None,
            "review_count": n,
            "completed_deals": deals["n"],
            "item_count": conn.execute(
                "SELECT COUNT(*) FROM items WHERE seller_id=? AND status='on'",
                (user_id,)).fetchone()[0]}


class ReportIn(BaseModel):
    target_type: str = Field(pattern=r"^(item|user)$")
    target_id: int
    reason: str = Field(min_length=1, max_length=100)
    detail: str | None = Field(default=None, max_length=500)


@app.post("/api/reports")
def create_report(body: ReportIn, u=Depends(require_user), conn=Depends(get_db)):
    if body.target_type == "item":
        if not conn.execute("SELECT 1 FROM items WHERE id=?", (body.target_id,)).fetchone():
            raise HTTPException(404, "被举报的商品不存在")
    else:
        if not conn.execute("SELECT 1 FROM users WHERE id=?", (body.target_id,)).fetchone():
            raise HTTPException(404, "被举报的用户不存在")
    cur = conn.execute(
        "INSERT INTO reports(reporter_id,target_type,target_id,reason,detail,created_at)"
        " VALUES(?,?,?,?,?,?)",
        (u["id"], body.target_type, body.target_id, body.reason, body.detail,
         int(time.time())))
    return {"ok": True, "id": cur.lastrowid}


@app.get("/api/reports")
def list_reports(status: str = "pending", u=Depends(require_admin), conn=Depends(get_db)):
    """举报后台：管理员专属"""
    rows = conn.execute(
        "SELECT r.*, reporter.nick AS reporter_nick FROM reports r"
        " JOIN users reporter ON reporter.id=r.reporter_id"
        + (" WHERE r.status=?" if status != "all" else ""),
        (status,) if status != "all" else ()).fetchall()
    return {"reports": [dict(r) for r in rows]}


class ReportHandleIn(BaseModel):
    status: str = Field(pattern=r"^(handled|resolved)$")
    note: str | None = Field(default=None, max_length=300)


@app.patch("/api/admin/reports/{rid}")
def handle_report(rid: int, body: ReportHandleIn, u=Depends(require_admin),
                  conn=Depends(get_db)):
    cur = conn.execute(
        "UPDATE reports SET status=?, note=?, handled_by=?, handled_at=?"
        " WHERE id=?", (body.status, body.note, u["id"], int(time.time()), rid))
    if cur.rowcount != 1:
        raise HTTPException(404, "举报记录不存在")
    return {"ok": True, "status": body.status}


@app.get("/api/health")
def health():
    return {"ok": True, "step": 5}


# 静态资源（上传图片 + 根路径前端，须放在所有 API 路由之后）
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")
if os.path.isdir(STATIC_DIR):
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    db.init_db()
    uvicorn.run(app, host="0.0.0.0", port=8000)

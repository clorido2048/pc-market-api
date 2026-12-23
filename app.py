"""app.py — MVP 第①步：服务端鉴权 API
用户表 PBKDF2 哈希、sessions 表 HttpOnly Cookie 会话、三层权限依赖。
踩坑规避（来自制作思路第 7 节）：
  - 中间件在响应发出前显式 commit，不用「依赖退出时提交」承担写入可见性
  - SQLite check_same_thread=False + WAL + timeout=15
"""
import time, secrets
from fastapi import FastAPI, Request, Response, Depends, HTTPException
from pydantic import BaseModel, Field
import db

app = FastAPI(title="刘转小站 MVP")

SESSION_COOKIE = "sid"
SESSION_TTL = 7 * 24 * 3600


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


def start_session(conn, user_id: int, response: Response):
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)",
        (token, user_id, int(time.time()) + SESSION_TTL),
    )
    response.set_cookie(SESSION_COOKIE, token, httponly=True,
                        samesite="lax", max_age=SESSION_TTL, path="/")


def user_dict(u) -> dict:
    return {"id": u["id"], "uid": u["uid"], "phone": u["phone"], "nick": u["nick"],
            "balance": u["balance"], "is_admin": bool(u["is_admin"])}


# ── 鉴权与账户 ──
class RegisterIn(BaseModel):
    phone: str = Field(pattern=r"^1[3-9]\d{9}$")
    pwd: str = Field(min_length=6)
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


# ── 商品（第②步：私信挂在商品上；读公开） ──
def item_dict(r) -> dict:
    return {"id": r["id"], "name": r["name"], "model": r["model"], "cond": r["cond"],
            "cat": r["cat"], "price": r["price"], "desc": r["desc"], "status": r["status"],
            "views": r["views"],
            "seller": {"uid": r["s_uid"], "nick": r["s_nick"]} if r["s_uid"] else None}


class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    model: str | None = Field(default=None, max_length=60)
    cond: str = "轻微使用痕迹"
    cat: str | None = None
    price: float = Field(ge=0)
    desc: str | None = Field(default=None, max_length=500)


@app.post("/api/items")
def publish_item(body: ItemIn, u=Depends(require_user), conn=Depends(get_db)):
    """发布商品（写需归属校验：任意登录用户可发布，seller_id=当前用户）"""
    cur = conn.execute(
        "INSERT INTO items(seller_id,name,model,cond,cat,price,desc,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (u["id"], body.name, body.model, body.cond, body.cat, body.price, body.desc,
         int(time.time())))
    return {"ok": True, "id": cur.lastrowid}


@app.get("/api/items")
def list_items(keyword: str = "", conn=Depends(get_db)):
    """公开列表：在售商品 + 卖家信息，可按关键字过滤"""
    rows = conn.execute(
        "SELECT i.*, u.uid AS s_uid, u.nick AS s_nick FROM items i"
        " JOIN users u ON u.id=i.seller_id WHERE i.status='on'"
        + ((" AND (i.name||i.model||i.desc) LIKE ?" if keyword else "")),
        ((f"%{keyword}%",) if keyword else ())).fetchall()
    return {"items": [item_dict(r) for r in rows]}


@app.get("/api/items/{item_id}")
def get_item(item_id: int, conn=Depends(get_db)):
    row = conn.execute(
        "SELECT i.*, u.uid AS s_uid, u.nick AS s_nick FROM items i"
        " JOIN users u ON u.id=i.seller_id WHERE i.id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "商品不存在")
    conn.execute("UPDATE items SET views=views+1 WHERE id=?", (item_id,))
    return item_dict(row)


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
    return {"ok": True, "conversation": conv_dict(conv, conn), "reused": False}


@app.get("/api/conversations")
def list_conversations(u=Depends(require_user), conn=Depends(get_db)):
    """我的会话列表 + 未读角标（他人发给我的、read_at IS NULL）"""
    rows = conn.execute(
        "SELECT c.*, i.name AS item_name, i.price AS item_price, seller.nick AS seller_nick,"
        " buyer.nick AS buyer_nick,"
        " (SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id"
        "   AND m.sender_id!=? AND m.read_at IS NULL) AS unread"
        " FROM conversations c"
        " JOIN items i ON i.id=c.item_id"
        " JOIN users seller ON seller.id=c.seller_id"
        " JOIN users buyer ON buyer.id=c.buyer_id"
        " WHERE c.buyer_id=? OR c.seller_id=?"
        " ORDER BY c.created_at DESC",
        (u["id"], u["id"], u["id"])).fetchall()
    return {"conversations": [{
        "id": r["id"], "item_id": r["item_id"], "item_name": r["item_name"],
        "item_price": r["item_price"], "seller_nick": r["seller_nick"],
        "buyer_nick": r["buyer_nick"], "unread": r["unread"]} for r in rows]}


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


@app.post("/api/conversations/{conv_id}/messages")
def send_message(conv_id: int, body: MsgIn, u=Depends(require_user), conn=Depends(get_db)):
    if not conv_participant(conn, conv_id, u["id"]):
        raise HTTPException(403, "无权访问该会话")
    cur = conn.execute(
        "INSERT INTO messages(conversation_id,sender_id,content,kind,created_at)"
        " VALUES(?,?,?,?,?)",
        (conv_id, u["id"], body.content, "text", int(time.time())))
    # 发给对方的未读 +1（对方视角无需额外接口，unread 查询实时汇总）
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


if __name__ == "__main__":
    import uvicorn
    db.init_db()
    uvicorn.run(app, host="0.0.0.0", port=8000)

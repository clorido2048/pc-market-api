"""第②步验收：私信咨询 API 测试（越权是第一优先级）"""
import json, time, urllib.request, urllib.error, http.cookiejar

BASE = "http://127.0.0.1:8000"
PASS, FAIL = 0, 0


class Client:
    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, method, path, body=None):
        req = urllib.request.Request(BASE + path, method=method)
        data = json.dumps(body).encode() if body is not None else None
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(req, data=data, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except Exception:
                return e.code, {"raw": raw.decode(errors="replace")[:100]}


A = Client()  # 买家（种子用户 13100000001）
B = Client()  # 卖家（种子用户 13100000002）
C = Client()  # 第三方（新注册，用于越权测试）


def t(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name} {extra}")


# 登录
t("A 登录", A.call("POST", "/api/auth/login",
                   {"phone": "13100000001", "pwd": "demo123456"})[0] == 200)
t("B 登录", B.call("POST", "/api/auth/login",
                   {"phone": "13100000002", "pwd": "demo123456"})[0] == 200)
suffix = str(int(time.time()))[-5:]
C.call("POST", "/api/auth/register", {"phone": f"137{suffix:0>8}", "pwd": "pass123"})
t("C 注册第三方", C.call("GET", "/api/me")[0] == 200)

# 商品列表
_, items = A.call("GET", "/api/items")
t("商品列表非空", len(items["items"]) >= 4, len(items["items"]))
# B 的 uid，用于定位 B 发布的商品
b_me = B.call("GET", "/api/me")[1]
b_uid = b_me["uid"]
target = next(i for i in items["items"] if i["seller"] and i["seller"]["uid"] == b_uid)
t("找到 B 发布的商品", target["id"] > 0, target)

# A 联系卖家 → 开聊
code, conv = A.call("POST", "/api/conversations", {"item_id": target["id"]})
t("A 开聊成功", code == 200, code)
cid = conv["conversation"]["id"]
t("会话拿到 id", cid > 0, cid)

# 重复开聊 → 复用同一会话
code, conv2 = A.call("POST", "/api/conversations", {"item_id": target["id"]})
t("重复开聊复用同一会话", code == 200 and conv2["conversation"]["id"] == cid
  and conv2.get("reused") is True, conv2)

# A 发消息
t("A 发消息", A.call("POST", f"/api/conversations/{cid}/messages",
                     {"content": "还在吗？能小刀吗？"})[0] == 200)

# B 会话列表：未读 1
_, b_convs = B.call("GET", "/api/conversations")
b_conv = next((c for c in b_convs["conversations"] if c["id"] == cid), None)
t("B 看到会话", b_conv is not None, b_convs)
t("B 未读角标 = 1", b_conv and b_conv["unread"] == 1, b_conv and b_conv["unread"])

# B 读消息（会话按 UNIQUE 复用，历史消息累积：断言内容存在而非恰好 1 条）
code, msgs = B.call("GET", f"/api/conversations/{cid}/messages")
t("B 读到 A 的消息", code == 200
  and any(m["content"] == "还在吗？能小刀吗？" for m in msgs["messages"]), msgs)

# B 回复
t("B 回复", B.call("POST", f"/api/conversations/{cid}/messages",
                   {"content": "最低 5000，包顺丰"})[0] == 200)

# B 标记已读 → A 的未读变 1（A 视角）
B.call("POST", f"/api/conversations/{cid}/read")
_, a_convs = A.call("GET", "/api/conversations")
a_conv = next(c for c in a_convs["conversations"] if c["id"] == cid)
t("B 标记已读后 A 未读 = 1", a_conv["unread"] == 1, a_conv["unread"])
A.call("POST", f"/api/conversations/{cid}/read")
_, a_convs2 = A.call("GET", "/api/conversations")
a_conv2 = next(c for c in a_convs2["conversations"] if c["id"] == cid)
t("A 自己标记已读后未读 = 0", a_conv2["unread"] == 0, a_conv2["unread"])

# 越权：第三方 C 一律 403
t("C 读会话消息 → 403", C.call("GET", f"/api/conversations/{cid}/messages")[0] == 403)
t("C 发消息 → 403", C.call("POST", f"/api/conversations/{cid}/messages",
                           {"content": "hi"})[0] == 403)
t("C 标记已读 → 403", C.call("POST", f"/api/conversations/{cid}/read")[0] == 403)
t("C 看不到会话列表", len(C.call("GET", "/api/conversations")[1]["conversations"]) == 0)

# 不能和自己商品开聊
_, a_items = A.call("GET", "/api/items")
a_uid = A.call("GET", "/api/me")[1]["uid"]
own = next(i for i in a_items["items"] if i["seller"] and i["seller"]["uid"] == a_uid)
t("A 联系自己商品 → 400", A.call("POST", "/api/conversations",
                                {"item_id": own["id"]})[0] == 400)

# 不存在的商品/会话
t("不存在的商品开聊 → 404", A.call("POST", "/api/conversations",
                                  {"item_id": 999999})[0] == 404)
t("不存在的会话读消息 → 403", A.call("GET", "/api/conversations/999999/messages")[0] in (403, 404))

print(f"\n第②步结果：{PASS} 通过 / {FAIL} 失败")
raise SystemExit(1 if FAIL else 0)

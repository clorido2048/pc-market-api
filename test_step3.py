"""第③步验收：订单 + 支付担保（全新账号跑，资金守恒是核心断言，可重复执行）"""
import json, time, urllib.request, urllib.error, http.cookiejar

BASE = "http://127.0.0.1:8000"
PASS, FAIL = 0, 0
TAG = str(int(time.time() * 1000))[-8:]  # 毫秒级后缀，避免短时间重跑手机号撞车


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


def t(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name} {extra}")


A = Client()  # 买家（全新）
B = Client()  # 卖家（全新）
C = Client()  # 第三方（全新）
t("A 注册", A.call("POST", "/api/auth/register",
                   {"phone": f"138{TAG[-5:]}001", "pwd": "pass123"})[0] == 200)
t("B 注册", B.call("POST", "/api/auth/register",
                   {"phone": f"138{TAG[-5:]}002", "pwd": "pass123"})[0] == 200)
t("C 注册", C.call("POST", "/api/auth/register",
                   {"phone": f"138{TAG[-5:]}003", "pwd": "pass123"})[0] == 200)

# B 发布一件商品
price = 1234.5
t("B 发布商品", B.call("POST", "/api/items",
                      {"name": f"验收专用显卡 {TAG}", "model": "RTX 3060",
                       "cond": "几乎全新", "cat": "显卡", "price": price})[0] == 200)
item = next(i for i in A.call("GET", "/api/items")[1]["items"]
            if i["name"] == f"验收专用显卡 {TAG}")
iid = item["id"]

# ── 下单三道锁 ──
oid = A.call("POST", "/api/orders", {"item_id": iid})[1]["order"]["id"]
t("下单成功", oid > 0, oid)
t("重复下单同一商品 → 409", A.call("POST", "/api/orders", {"item_id": iid})[0] == 409)
t("卖家自买 → 400", B.call("POST", "/api/orders", {"item_id": iid})[0] == 400)


def bal(client):
    return client.call("GET", "/api/me")[1]["balance"]


def escrow_net(oid):
    return A.call("GET", f"/api/orders/{oid}")[1]["order"]["escrow_net"]


# ── 支付（余额不足 → 402；重复支付 → 409） ──
bal_a0 = bal(A)
t("余额不足支付 → 402", A.call("POST", f"/api/orders/{oid}/pay")[0] == 402)
A.call("POST", "/api/wallet/topup", {"amount": 5000})
t("充值后支付成功", A.call("POST", f"/api/orders/{oid}/pay")[0] == 200)
t("支付后 pending_ship", A.call("GET", f"/api/orders/{oid}")[1]["order"]["status"] == "pending_ship")
t("买家扣款守恒", abs(bal(A) - (bal_a0 + 5000 - price)) < 1e-6,
  f"{bal(A)} vs {bal_a0 + 5000 - price}")
t("托管流水 in = 订单金额", abs(escrow_net(oid) - price) < 1e-6, escrow_net(oid))
t("重复支付 → 409", A.call("POST", f"/api/orders/{oid}/pay")[0] == 409)

# ── 发货（卖家专属，运单必填） ──
t("C 越权发货 → 403", C.call("POST", f"/api/orders/{oid}/ship",
                            {"carrier": "顺丰", "tracking_no": "SF1"})[0] == 403)
t("A（买家）发货 → 403", A.call("POST", f"/api/orders/{oid}/ship",
                               {"carrier": "顺丰", "tracking_no": "SF1"})[0] == 403)
t("B 发货成功 → pending_receive", B.call("POST", f"/api/orders/{oid}/ship",
      {"carrier": "顺丰", "tracking_no": f"SF{TAG}"})[1]["order"]["status"] == "pending_receive")
t("缺运单号发货 → 422", A.call("POST", f"/api/orders/{oid}/ship",
                              {"carrier": "顺丰"})[0] == 422)

# ── 确认收货（买家专属 → completed + 放款进卖家钱包） ──
bal_b0 = bal(B)
t("C 越权确认 → 403", C.call("POST", f"/api/orders/{oid}/confirm")[0] == 403)
t("B（卖家）确认 → 403", B.call("POST", f"/api/orders/{oid}/confirm")[0] == 403)
t("A 确认收货成功", A.call("POST", f"/api/orders/{oid}/confirm")[0] == 200)
t("订单 completed", A.call("GET", f"/api/orders/{oid}")[1]["order"]["status"] == "completed")
t("卖家放款到账守恒", abs(bal(B) - (bal_b0 + price)) < 1e-6,
  f"{bal(B)} vs {bal_b0 + price}")
t("托管净额归零（钱货两清）", abs(escrow_net(oid)) < 1e-6, escrow_net(oid))
t("商品自动下架", A.call("GET", f"/api/items/{iid}")[1]["status"] == "off")

# ── 取消链路（已付款订单取消 → 退款回买家） ──
iid2 = B.call("POST", "/api/items", {"name": f"验收专用主板 {TAG}", "price": 300})[1]["id"]
oid2 = A.call("POST", "/api/orders", {"item_id": iid2})[1]["order"]["id"]
A.call("POST", f"/api/orders/{oid2}/pay")
t("取消已付款订单成功", A.call("POST", f"/api/orders/{oid2}/cancel")[0] == 200)
t("取消后状态 cancelled", A.call("GET", f"/api/orders/{oid2}")[1]["order"]["status"] == "cancelled")
t("退款回买家余额守恒", abs(bal(A) - (bal_a0 + 5000 - price)) < 1e-6,
  f"{bal(A)} vs {bal_a0 + 5000 - price}")
t("取消后不能再确认/发货", A.call("POST", f"/api/orders/{oid2}/confirm")[0] == 409)

print(f"\n第③步结果：{PASS} 通过 / {FAIL} 失败")
raise SystemExit(1 if FAIL else 0)

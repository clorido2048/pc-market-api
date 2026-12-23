"""第④步验收：物流轨迹 + 超时自动确认兜底（全新账号跑，可重复执行）"""
import json, time, sqlite3, urllib.request, urllib.error, http.cookiejar

BASE = "http://127.0.0.1:8000"
DB = "/sdcard/dsh_workspace/#2folder/pc-market-mvp/data/market.db"
PASS, FAIL = 0, 0
TAG = str(int(time.time() * 1000))[-8:]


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


A = Client()  # 买家
B = Client()  # 卖家
C = Client()  # 第三方
A.call("POST", "/api/auth/register", {"phone": f"139{TAG[-5:]}001", "pwd": "pass123"})
B.call("POST", "/api/auth/register", {"phone": f"139{TAG[-5:]}002", "pwd": "pass123"})
C.call("POST", "/api/auth/register", {"phone": f"139{TAG[-5:]}003", "pwd": "pass123"})

iid = B.call("POST", "/api/items", {"name": f"物流验收键鼠套装 {TAG}", "price": 250})[1]["id"]
oid = A.call("POST", "/api/orders", {"item_id": iid})[1]["order"]["id"]
A.call("POST", "/api/wallet/topup", {"amount": 1000})
A.call("POST", f"/api/orders/{oid}/pay")

# ── 发货 → 物流轨迹（刚发货：只有已揽收，无已签收） ──
t("B 发货成功", B.call("POST", f"/api/orders/{oid}/ship",
                      {"carrier": "顺丰速运", "tracking_no": f"SF{TAG}"})[0] == 200)
code, track = A.call("GET", f"/api/orders/{oid}/tracking")
t("轨迹接口 200", code == 200, code)
labels = [n["label"] for n in track["nodes"]]
t("轨迹含已揽收", "已揽收" in labels, labels)
t("刚发货不含已签收", "已签收" not in labels, labels)
t("轨迹带回快递公司与运单号", track["carrier"] == "顺丰速运"
  and track["tracking_no"] == f"SF{TAG}", track)

# 越权：第三方看物流 → 403
t("C 看物流 → 403", C.call("GET", f"/api/orders/{oid}/tracking")[0] == 403)
# 未发货订单看轨迹 → 409（新订单未支付发货）
oid2 = B.call("POST", "/api/items", {"name": f"未发货商品 {TAG}", "price": 100})[1]["id"]
oid2 = A.call("POST", "/api/orders", {"item_id": oid2})[1]["order"]["id"]
t("未发货看轨迹 → 409", A.call("GET", f"/api/orders/{oid2}/tracking")[0] == 409)

# ── 确认收货 → 轨迹含已签收 ──
A.call("POST", f"/api/orders/{oid}/confirm")
_, track2 = A.call("GET", f"/api/orders/{oid}/tracking")
labels2 = [n["label"] for n in track2["nodes"]]
t("确认后轨迹含已签收", "已签收" in labels2 and "已揽收" in labels2, labels2)

# ── 超时兜底：把 shipped_at 改成 8 天前 → 查询订单自动确认放款 ──
oid3 = B.call("POST", "/api/items", {"name": f"超时兜底电源 {TAG}", "price": 400})[1]["id"]
oid3 = A.call("POST", "/api/orders", {"item_id": oid3})[1]["order"]["id"]
A.call("POST", "/api/wallet/topup", {"amount": 1000})
A.call("POST", f"/api/orders/{oid3}/pay")
B.call("POST", f"/api/orders/{oid3}/ship", {"carrier": "中通", "tracking_no": f"ZT{TAG}"})
bal_b0 = B.call("GET", "/api/me")[1]["balance"]
conn = sqlite3.connect(DB)
conn.execute("UPDATE orders SET shipped_at=? WHERE id=?",
             (int(time.time()) - 8 * 86400, oid3))
conn.commit()
conn.close()
code, detail = A.call("GET", f"/api/orders/{oid3}")
t("超时订单查询触发自动确认", code == 200 and detail.get("auto_confirmed") is True, detail)
t("自动确认后状态 completed", detail["order"]["status"] == "completed", detail["order"]["status"])
bal_b1 = B.call("GET", "/api/me")[1]["balance"]
t("超时放款到账守恒", abs(bal_b1 - (bal_b0 + 400)) < 1e-6, f"{bal_b1} vs {bal_b0 + 400}")
_, track3 = A.call("GET", f"/api/orders/{oid3}/tracking")
t("超时后轨迹含已签收", any(n["label"] == "已签收" for n in track3["nodes"]))

print(f"\n第④步结果：{PASS} 通过 / {FAIL} 失败")
raise SystemExit(1 if FAIL else 0)

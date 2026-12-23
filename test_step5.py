"""第⑤步验收：评价 / 信用聚合 / 举报与管理员后台（全新账号跑，可重复执行）"""
import json, time, urllib.request, urllib.error, http.cookiejar

BASE = "http://127.0.0.1:8000"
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
ADMIN = Client()  # 管理员（种子账号）
for c, ph in [(A, f"150{TAG[-5:]}001"), (B, f"150{TAG[-5:]}002"),
              (C, f"150{TAG[-5:]}003")]:
    c.call("POST", "/api/auth/register", {"phone": ph, "pwd": "pass123"})
t("管理员登录", ADMIN.call("POST", "/api/auth/login",
                          {"phone": "13000000000", "pwd": "demo123456"})[0] == 200)

# 走完整交易链到 completed
iid = B.call("POST", "/api/items", {"name": f"评价验收显示器 {TAG}", "price": 800})[1]["id"]
oid = A.call("POST", "/api/orders", {"item_id": iid})[1]["order"]["id"]
A.call("POST", "/api/wallet/topup", {"amount": 1000})
A.call("POST", f"/api/orders/{oid}/pay")
B.call("POST", f"/api/orders/{oid}/ship", {"carrier": "顺丰", "tracking_no": f"SF{TAG}"})
A.call("POST", f"/api/orders/{oid}/confirm")
t("订单走链到 completed", A.call("GET", f"/api/orders/{oid}")[1]["order"]["status"] == "completed")

# ── 评价规则 ──
t("买家评价成功", A.call("POST", f"/api/orders/{oid}/review",
                        {"rating": 5, "content": "成色不错，发货快"})[0] == 200)
t("重复评价 → 409（一单一评）", A.call("POST", f"/api/orders/{oid}/review",
                                      {"rating": 4})[0] == 409)
t("卖家评价他人订单 → 403", B.call("POST", f"/api/orders/{oid}/review",
                                  {"rating": 5})[0] == 403)
t("第三方评价 → 403", C.call("POST", f"/api/orders/{oid}/review",
                             {"rating": 5})[0] == 403)
oid_unpaid = B.call("POST", "/api/items", {"name": f"未付款商品 {TAG}", "price": 100})[1]["id"]
oid_unpaid = A.call("POST", "/api/orders", {"item_id": oid_unpaid})[1]["order"]["id"]
t("未完成订单评价 → 409", A.call("POST", f"/api/orders/{oid_unpaid}/review",
                                 {"rating": 5})[0] == 409)
t("评分越界 → 422", A.call("POST", f"/api/orders/{oid}/review",
                           {"rating": 0})[0] == 422)

# ── 卖家公开档案：信用分实时聚合 ──
b_uid = B.call("GET", "/api/me")[1]["uid"]
_, prof = A.call("GET", f"/api/users/{B.call('GET','/api/me')[1]['id']}/profile")
t("档案可匿名查看", _ == 200)
t("信用分 = 5×20 = 100", prof["credit_score"] == 100.0, prof)
t("好评率 100%", prof["good_rate"] == 100, prof)
t("评价数 1", prof["review_count"] == 1, prof)
t("已完成成交 1", prof["completed_deals"] == 1, prof)

# ── 举报 ──
rid = A.call("POST", "/api/reports", {"target_type": "item", "target_id": iid,
                                       "reason": "描述不符", "detail": "说是几乎全新，实际有划痕"})[1]["id"]
t("A 举报商品成功", rid > 0, rid)
t("举报不存在商品 → 404", A.call("POST", "/api/reports",
                                 {"target_type": "item", "target_id": 999999,
                                  "reason": "x"})[0] == 404)
t("举报不存在用户 → 404", A.call("POST", "/api/reports",
                                {"target_type": "user", "target_id": 999999,
                                 "reason": "x"})[0] == 404)
t("target_type 非法 → 422", A.call("POST", "/api/reports",
                                   {"target_type": "order", "target_id": 1,
                                    "reason": "x"})[0] == 422)
t("未登录举报 → 401", C.call("POST", "/api/auth/logout")[0] == 200
  and C.call("POST", "/api/reports", {"target_type": "item", "target_id": iid,
                                      "reason": "x"})[0] == 401)

# ── 举报后台：管理员专属 ──
t("B（普通用户）看举报后台 → 403", B.call("GET", "/api/reports")[0] == 403)
t("C（未登录）看举报后台 → 401", C.call("GET", "/api/reports")[0] == 401)
_, reports = ADMIN.call("GET", "/api/reports")
t("管理员看到待处理举报", len(reports["reports"]) >= 1, reports)
my = next((r for r in reports["reports"] if r["id"] == rid), None)
t("举报详情含原因与详情", my and my["reason"] == "描述不符"
  and my["detail"] and my["status"] == "pending", my)
t("管理员处理举报", ADMIN.call("PATCH", f"/api/admin/reports/{rid}",
                              {"status": "handled",
                               "note": "联系双方核实，判定描述属实，已提醒卖家"})[0] == 200)
_, reports2 = ADMIN.call("GET", "/api/reports?status=all")
handled = next((r for r in reports2["reports"] if r["id"] == rid), None)
t("处理后状态 handled + 处理说明", handled and handled["status"] == "handled"
  and handled["note"], handled)

print(f"\n第⑤步结果：{PASS} 通过 / {FAIL} 失败")
raise SystemExit(1 if FAIL else 0)

"""第①步验收：服务端鉴权 API 测试（思路文档第 6 节 API 层用例）"""
import json, time, urllib.request, urllib.error, http.cookiejar

BASE = "http://127.0.0.1:8000"
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

PASS, FAIL = 0, 0


def call(method, path, body=None, expect=None, desc=""):
    global PASS, FAIL
    req = urllib.request.Request(BASE + path, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with opener.open(req, data=data, timeout=10) as r:
            code, payload = r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        code = e.code
        raw = e.read()
        try:
            payload = json.loads(raw or b"{}")
        except Exception:
            payload = {"raw": raw.decode(errors="replace")[:120]}
    ok = expect is None or code == expect
    if ok:
        PASS += 1
        print(f"PASS [{code}] {method} {path} {desc}")
    else:
        FAIL += 1
        print(f"FAIL [{code}] {method} {path} {desc} (期望 {expect}) {payload}")
    return code, payload


# 0. 健康检查
call("GET", "/api/health", expect=200, desc="服务存活")

# 1. 注册
suffix = str(int(time.time()))[-5:]
phone = f"139{suffix:0>8}"[:11]
call("POST", "/api/auth/register", {"phone": phone, "pwd": "pass123", "nick": "验收员"},
     expect=200, desc="注册新用户")
call("POST", "/api/auth/register", {"phone": phone, "pwd": "pass123"},
     expect=409, desc="重复注册被拒")

# 2. 非法输入
call("POST", "/api/auth/register", {"phone": "12345", "pwd": "pass123"},
     expect=422, desc="手机号格式错误")
call("POST", "/api/auth/register", {"phone": phone + "1", "pwd": "123"},
     expect=422, desc="密码过短")

# 3. 登录（错误密码 / 正确密码）
call("POST", "/api/auth/login", {"phone": phone, "pwd": "wrong!!"},
     expect=401, desc="错误密码被拒")
call("POST", "/api/auth/login", {"phone": phone, "pwd": "pass123"},
     expect=200, desc="登录成功")

# 4. 会话立即可见（中间件提交规避点：登录后紧接 /api/me 必须读到）
me = call("GET", "/api/me", expect=200, desc="登录后立即读 /api/me")
assert me[1]["nick"] == "验收员", "昵称不符"

# 5. 登出后会话失效
call("POST", "/api/auth/logout", expect=200, desc="登出")
call("GET", "/api/me", expect=401, desc="登出后 /api/me 未登录")

# 6. 昵称冷却（重新登录刚注册的新用户，保证可重复执行）
call("POST", "/api/auth/login", {"phone": phone, "pwd": "pass123"},
     expect=200, desc="重新登录新用户")
call("PATCH", "/api/me/nick", {"nick": "新昵称A"}, expect=200, desc="首次改昵称成功")
call("PATCH", "/api/me/nick", {"nick": "新昵称B"}, expect=429, desc="30 天内二次修改被拒(429)")

# 7. 虚拟钱包充值
bal0 = call("GET", "/api/me")[1]["balance"]
call("POST", "/api/wallet/topup", {"amount": 100}, expect=200, desc="充值 100")
bal1 = call("GET", "/api/me")[1]["balance"]
if abs(bal1 - bal0 - 100) < 1e-6:
    PASS += 1
    print(f"PASS 余额 {bal0} → {bal1} 守恒")
else:
    FAIL += 1
    print(f"FAIL 余额不守恒 {bal0} → {bal1}")

# 8. 越权：未登录改昵称
call("POST", "/api/auth/logout", expect=200, desc="登出")
call("PATCH", "/api/me/nick", {"nick": "x"}, expect=401, desc="未登录改昵称被拒")

print(f"\n第①步结果：{PASS} 通过 / {FAIL} 失败")
raise SystemExit(1 if FAIL else 0)

# 刘转小站 MVP（FastAPI + SQLite）

按《PC二手集市_MVP制作思路》五步顺序实现的可交易 MVP：

| 步骤 | 内容 | 验收 |
|---|---|---|
| ① 服务端鉴权 | PBKDF2 密码哈希、HttpOnly Cookie 会话、昵称 30 天冷却、虚拟钱包 | test_step1.py 19 项 |
| ② 私信咨询 | 会话 UNIQUE 去重、未读角标、越权 403 | test_step2.py 22 项 |
| ③ 订单+支付担保 | 状态机、下单三道锁、escrow_ledger 流水、资金守恒 | test_step3.py 28 项 |
| ④ 物流与确认收货 | 模拟轨迹时间轴、7 天超时自动确认兜底 | test_step4.py 12 项 |
| ⑤ 评价/信用/举报 | 一单一评、信用分实时聚合、管理员举报后台 | test_step5.py 24 项 |

## 运行

```bash
pip install -r requirements.txt
python3 db.py        # 初始化数据库（幂等）
python3 app.py       # 启动 → http://127.0.0.1:8000
```

- 接口文档（Swagger）：http://127.0.0.1:8000/docs
- 验收套件：依次跑 `python3 test_step1.py` … `test_step5.py`（105 项断言全绿）

## 演示账号（种子数据，密码均为 demo123456）

| 角色 | 手机号 |
|---|---|
| 管理员（举报后台） | 13000000000 |
| 演示用户 | 13100000001 / 13100000002 |

## 结构

- `db.py` — 建表（users/sessions/items/conversations/messages/orders/escrow_ledger/reviews/reports）、种子数据、PBKDF2 哈希、WAL 连接
- `app.py` — 全部 API：鉴权、商品、私信、订单状态机、担保流水、物流轨迹、评价、信用聚合、举报治理
- `data/market.db` — SQLite（删掉即重置演示数据）
- `static/` `uploads/` — 前端三件套与上传目录（第⑥步接入）

## 设计要点（来自制作思路）

- 托管余额 = Σin − Σout − Σrefund，永远可从流水重算，禁止直接改总数
- 状态迁移全部「身份校验 + 状态校验 + 条件 UPDATE + rowcount 校验」
- 中间件在响应发出前显式 commit（规避 FastAPI 依赖退出提交的时序坑）
- SQLite `check_same_thread=False` + WAL + timeout=15（规避 database is locked）
- 模拟边界：虚拟钱包、模拟物流、账号密码登录——上线时替换点都留在接口层

"""db.py — 建表、种子数据、连接与密码哈希（MVP 第①步：服务端鉴权）"""
import os, sqlite3, secrets, hashlib, hmac

BASE = os.path.dirname(os.path.abspath(__file__))
# DATA_DIR 指向持久卷（Railway 上设为 /data），本地默认仍是 ./data，保证部署后数据不丢
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE, "data")
DB_PATH = os.path.join(DATA_DIR, "market.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  uid         TEXT UNIQUE,                   -- U + 12 位去歧义字符，终身不可改
  phone       TEXT UNIQUE NOT NULL,
  pwd_hash    TEXT NOT NULL,               -- PBKDF2-HMAC-SHA256
  salt        TEXT NOT NULL,
  nick        TEXT NOT NULL,
  balance     REAL NOT NULL DEFAULT 0,     -- 虚拟钱包（MVP 模拟）
  nick_at     INTEGER,                     -- 上次改昵称时间，30 天冷却
  is_admin    INTEGER NOT NULL DEFAULT 0,
  created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
  token       TEXT PRIMARY KEY,            -- 高熵随机 token
  user_id     INTEGER NOT NULL REFERENCES users(id),
  expires_at  INTEGER NOT NULL             -- 7 天有效
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS items (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  seller_id   INTEGER NOT NULL REFERENCES users(id),
  name        TEXT NOT NULL,
  model       TEXT,
  cond        TEXT,
  cat         TEXT,
  price       REAL NOT NULL,
  desc        TEXT,
  imgs        TEXT,                        -- JSON 数组（MVP 存路径占位）
  status      TEXT NOT NULL DEFAULT 'on',   -- on / off
  views       INTEGER NOT NULL DEFAULT 0,
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_seller ON items(seller_id);
CREATE TABLE IF NOT EXISTS conversations (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id     INTEGER NOT NULL REFERENCES items(id),
  buyer_id    INTEGER NOT NULL REFERENCES users(id),
  seller_id   INTEGER NOT NULL REFERENCES users(id),
  created_at  INTEGER NOT NULL,
  UNIQUE(item_id, buyer_id, seller_id)     -- 同一买家对同一商品只一条会话
);
CREATE TABLE IF NOT EXISTS messages (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id INTEGER NOT NULL REFERENCES conversations(id),
  sender_id     INTEGER NOT NULL REFERENCES users(id),
  content       TEXT NOT NULL,
  kind          TEXT NOT NULL DEFAULT 'text',
  read_at       INTEGER,                    -- NULL=未读；非 sender 的消息可标记已读
  created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id);
CREATE TABLE IF NOT EXISTS orders (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id     INTEGER NOT NULL REFERENCES items(id),
  buyer_id    INTEGER NOT NULL REFERENCES users(id),
  seller_id   INTEGER NOT NULL REFERENCES users(id),
  item_name   TEXT NOT NULL,               -- 下单快照：改价/下架不影响已成立订单
  price       REAL NOT NULL,               -- 下单快照
  status      TEXT NOT NULL DEFAULT 'pending_pay',
              -- pending_pay → pending_ship → pending_receive → completed
              --             → refunded / cancelled
  carrier     TEXT,                        -- 发货必填
  tracking_no TEXT,
  paid_at     INTEGER, shipped_at INTEGER, completed_at INTEGER, closed_at INTEGER,
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_buyer ON orders(buyer_id);
CREATE INDEX IF NOT EXISTS idx_orders_seller ON orders(seller_id);
CREATE TABLE IF NOT EXISTS escrow_ledger (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id    INTEGER NOT NULL REFERENCES orders(id),
  user_id     INTEGER NOT NULL REFERENCES users(id),
  amount      REAL NOT NULL,
  direction   TEXT NOT NULL,               -- in=买家付款托管 / out=放款给卖家 / refund=退款
  note        TEXT,
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_order ON escrow_ledger(order_id);
CREATE TABLE IF NOT EXISTS reviews (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id    INTEGER NOT NULL UNIQUE REFERENCES orders(id),  -- 一单一评
  reviewer_id INTEGER NOT NULL REFERENCES users(id),
  rating      INTEGER NOT NULL CHECK(rating BETWEEN 1 AND 5),
  content     TEXT,
  created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  reporter_id INTEGER NOT NULL REFERENCES users(id),
  target_type TEXT NOT NULL,               -- item / user
  target_id   INTEGER NOT NULL,
  reason      TEXT NOT NULL,
  detail      TEXT,
  status      TEXT NOT NULL DEFAULT 'pending',  -- pending / handled / resolved
  handled_by  INTEGER REFERENCES users(id),
  handled_at  INTEGER,
  note        TEXT,                        -- 管理员处理说明
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_status ON reports(status);
CREATE TABLE IF NOT EXISTS favorites (
  user_id     INTEGER NOT NULL REFERENCES users(id),
  item_id     INTEGER NOT NULL REFERENCES items(id),
  created_at  INTEGER NOT NULL,
  PRIMARY KEY (user_id, item_id)
);
CREATE TABLE IF NOT EXISTS histories (
  user_id     INTEGER NOT NULL REFERENCES users(id),
  item_id     INTEGER NOT NULL REFERENCES items(id),
  created_at  INTEGER NOT NULL,
  PRIMARY KEY (user_id, item_id)
);
"""

ADMIN_PHONE = "13000000000"   # 种子管理员（演示）
DEMO_PHONES = ["13100000001", "13100000002"]  # 演示用户

DEMO_ITEMS = [
    # (卖家手机号, 名称, 型号, 成色, 分类, 价格, 描述)
    ("13100000001", "华硕天选4 笔记本", "R7-7735H/RTX4060", "几乎全新", "笔电", 5299, "毕业出，无暗病，电池98%"),
    ("13100000001", "技嘉RTX 3070Ti", "GV-N307TGAMINGOC", "明显使用痕迹", "显卡", 2980, "矿潮前购入，非矿卡"),
    ("13100000002", "苹果MacBook Pro", "M1 16G/512G", "轻微使用痕迹", "笔电", 6300, "循环次数少，外观完好"),
    ("13100000002", "金士顿内存条", "DDR4 3200 16G×2", "几乎全新", "内存条", 520, "马甲条，灯效，无暗病"),
]


def connect():
    """SQLite 连接：WAL + 跨线程复用 + 长超时（异步框架线程池会复用连接）"""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def hash_pwd(pwd: str, salt: str | None = None) -> tuple[str, str]:
    """PBKDF2-HMAC-SHA256：16 字节随机盐 + 20 万次迭代"""
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode(), bytes.fromhex(salt), 200_000)
    return dk.hex(), salt


def gen_uid() -> str:
    chars = "abcdefghjkmnpqrstuvwxyz23456789"
    return "U" + "".join(secrets.choice(chars) for _ in range(12))


def seed(conn):
    """种子数据：管理员 + 演示用户（幂等）"""
    import time
    now = int(time.time())
    for phone, is_admin in [(ADMIN_PHONE, 1)] + [(p, 0) for p in DEMO_PHONES]:
        if conn.execute("SELECT 1 FROM users WHERE phone=?", (phone,)).fetchone():
            continue
        h, s = hash_pwd("demo123456")
        conn.execute(
            "INSERT INTO users(uid,phone,pwd_hash,salt,nick,balance,is_admin,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (gen_uid(), phone, h, s, f"用户{phone[-4:]}", 1000.0 if is_admin else 500.0, is_admin, now),
        )
    # 演示商品（items 表为空时才种，避免重复）
    if not conn.execute("SELECT 1 FROM items LIMIT 1").fetchone():
        for seller_phone, name, model, cond, cat, price, desc in DEMO_ITEMS:
            row = conn.execute("SELECT id FROM users WHERE phone=?", (seller_phone,)).fetchone()
            conn.execute(
                "INSERT INTO items(seller_id,name,model,cond,cat,price,desc,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (row["id"], name, model, cond, cat, price, desc, now),
            )
    conn.commit()


def migrate_legacy(conn):
    """兼容早期部署可能使用的单数表名，避免切换部署后收藏/历史丢失"""
    import time
    for old, new in (("favorite", "favorites"), ("history", "histories")):
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (old,)).fetchone():
            continue
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({old})")}
        if not {"user_id", "item_id"} <= cols:
            continue
        ts = "created_at" if "created_at" in cols else str(int(time.time()))
        conn.execute(f"INSERT OR IGNORE INTO {new}(user_id,item_id,created_at)"
                     f" SELECT user_id,item_id,{ts} FROM {old}")


def init_db():
    conn = connect()
    conn.executescript(SCHEMA)
    migrate_legacy(conn)
    seed(conn)
    conn.commit()
    conn.close()
    print(f"[db] 初始化完成 → {DB_PATH}")


if __name__ == "__main__":
    init_db()

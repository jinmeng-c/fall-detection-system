# -*- coding: utf-8 -*-
"""
跌倒检测监控后台（Flask 后端 + H5 网页）
================================================================
    前端 H5，后台 Python（Flask）
    设备[ESP32] → 云平台 → python后端 → 映射到 web 网页

职责：
    1. 接收云平台转发来的事件（/api/event），存入 SQLite
    2. 收到跌倒事件时调用 notify.py 发邮件 / 短信 / 语音电话
    3. 维护设备在线状态（/api/heartbeat 由 mqtt_bridge.py 调用）
    4. 提供 H5 监控网页（含二维码，手机扫码即可查看）
    5. 管理老人住址与紧急联系人（/api/config）

启动：
    python 服务器.py
    浏览器打开 http://127.0.0.1:5000

依赖：
    pip install flask qrcode[pil]
================================================================
"""

import copy
import io
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta

from functools import wraps

from flask import (Flask, Response, jsonify, redirect,
                   render_template_string, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

# 告警通知模块（邮件 / 短信 / 语音电话）
try:
    import notify
except ImportError:
    notify = None


# ============================================================
# 基础配置
# ============================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "events.db")
CONFIG_PATH = os.path.join(BASE_DIR, "device_config.json")

DEFAULT_CONFIG = {
    # 老人住址：跌倒告警时随通知一起发出
    "address": "福建信息职业技术学院物联网2411",
    "contacts": [
        {"name": "曹佳敏", "phone": "13800138000",
         "email": ""}
    ],
    # ---------- 登录认证 ----------
    "login_user": "admin",     # 登录用户名
    "login_pass": "",          # 密码哈希，首次运行自动生成
    "secret_key": "",          # 会话签名密钥，首次运行自动生成
    "api_key": "",             # 设备接口密钥，首次运行自动生成
}

# 会话有效期（秒）：12 小时
SESSION_LIFETIME = 12 * 3600

# 超过这个秒数没收到心跳就判定设备离线
OFFLINE_AFTER_S = 15


app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["PERMANENT_SESSION_LIFETIME"] = SESSION_LIFETIME

# 设备在线状态（内存缓存，由 /api/heartbeat 更新）
device_status = {
    "device": "-",
    "last_seen": 0.0,
    "last_data": None,
    "online_since": 0.0,   # 本次上线时刻：用于计算「已在线多久」，而不是「距上次心跳多久」
}


# ============================================================
# 数据库
# ============================================================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT,
            type TEXT,
            data TEXT
        )
    """)
    # 老库自动升级：补上「通知结果」列，避免已有数据丢失
    cols = [r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()]
    if "notify_result" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN notify_result TEXT")

    # 操作审计：谁注册了、谁改了资料、谁改了密码……
    conn.execute("""
        CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT,
            actor TEXT,
            action TEXT,
            detail TEXT
        )
    """)
    conn.commit()
    conn.close()


def add_audit(actor, action, detail=""):
    """记一条操作审计。失败绝不影响主流程。"""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO audit (time, actor, action, detail) VALUES (?,?,?,?)",
            (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             str(actor or "-"), str(action or ""), str(detail or "")))
        conn.commit()
        conn.close()
    except Exception as e:
        print("[审计] 写入失败: %s" % e)


# ============================================================
# 配置读写
# ============================================================
def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            # 兼容旧版单项联系人配置 → 转成 contacts 列表
            if "contacts" not in cfg or not isinstance(cfg["contacts"], list):
                contacts = []
                if cfg.get("contact_name") or cfg.get("contact_phone"):
                    contacts.append({
                        "name": cfg.get("contact_name", ""),
                        "phone": cfg.get("contact_phone", ""),
                    })
                if not contacts:
                    contacts = copy.deepcopy(DEFAULT_CONFIG["contacts"])
                cfg["contacts"] = contacts

            # 老配置兼容：给每个联系人补齐 email 字段
            normalized = []
            for c in cfg["contacts"]:
                if not isinstance(c, dict):
                    continue
                normalized.append({
                    "name": str(c.get("name", "") or "").strip(),
                    "phone": str(c.get("phone", "") or "").strip(),
                    "email": str(c.get("email", "") or "").strip(),
                })
            cfg["contacts"] = normalized or copy.deepcopy(DEFAULT_CONFIG["contacts"])
            cfg.setdefault("address", DEFAULT_CONFIG["address"])
            return cfg
        except Exception:
            pass
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg):
    # 清掉旧字段，避免配置文件冗余
    cfg.pop("contact_name", None)
    cfg.pop("contact_phone", None)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def sanitize_config(cfg, admin=False):
    """下发给浏览器的配置副本：抹掉所有密钥，只保留「是否已配置」标记。

    原先首页把整份配置塞进页面、/api/config 也原样返回，等于把会话密钥、
    设备 API Key 与密码哈希都暴露给了任何登录用户。
    多个家属共用同一个登录账号时，这个问题就变成了互相可见。
    注册码只有管理员看得到明文，普通成员一律打码。
    """
    safe = copy.deepcopy(cfg)
    for k in ("secret_key", "api_key", "login_pass", "session_version"):
        safe.pop(k, None)
    safe["has_api_key"] = bool(cfg.get("api_key"))
    code = str(cfg.get("register_code") or "")
    safe["register_code"] = code if admin else ("*" * len(code) if code else "")
    safe["register_code_set"] = bool(code)
    contacts = []
    for c in (cfg.get("contacts") or []):
        if not isinstance(c, dict):
            continue
        contacts.append({
            "name": c.get("name", ""),
            "phone": c.get("phone", ""),
            "email": c.get("email", ""),
        })
    safe["contacts"] = contacts
    return safe


def _valid_email(s):
    """邮箱格式的轻量校验（不追求 RFC 完整，挡住明显填错即可）"""
    if not s or len(s) > 120 or s.count("@") != 1 or " " in s:
        return False
    local, _, domain = s.partition("@")
    return bool(local) and "." in domain and not domain.startswith(".") \
        and not domain.endswith(".")


# ============================================================
# 用户与权限（注册用户 = 登录账号 = 紧急联系人，三者合一）
# ============================================================
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
PHONE_RE = re.compile(r"^1[3-9]\d{9}$")


def _check_password_strength(pwd):
    """防呆：密码至少 8 位且同时含字母和数字"""
    if len(pwd) < 8:
        return False, "密码至少 8 位"
    if not re.search(r"[A-Za-z]", pwd) or not re.search(r"\d", pwd):
        return False, "密码需同时包含字母和数字"
    return True, ""


def init_users():
    """建立用户表，并在首次升级时把旧配置里的单账号与联系人迁进来。"""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            pass_hash TEXT DEFAULT '',
            role TEXT NOT NULL DEFAULT 'member',
            name TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            email TEXT DEFAULT '',
            active INTEGER DEFAULT 1,
            session_ver INTEGER DEFAULT 1,
            created_at TEXT
        )
    """)
    # 老库升级：补上「个人会话版本」列（用于只让本人会话失效）
    ucols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
    if "session_ver" not in ucols:
        conn.execute("ALTER TABLE users ADD COLUMN session_ver INTEGER DEFAULT 1")
        print("[迁移] users 表已补充 session_ver 列")
    conn.commit()

    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        cfg = load_config()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        used = set()

        admin_user = (cfg.get("login_user") or "admin").strip() or "admin"
        conn.execute(
            "INSERT INTO users (username, pass_hash, role, name, phone, email,"
            " active, created_at) VALUES (?,?,?,?,?,?,1,?)",
            (admin_user, cfg.get("login_pass") or "", "admin", "管理员",
             "", "", now))
        used.add(admin_user)
        print("[迁移] 管理员账号已并入用户表: %s" % admin_user)

        for idx, c in enumerate(cfg.get("contacts") or [], 1):
            mail = str(c.get("email") or "").strip()
            base = mail.split("@")[0] if "@" in mail else ""
            if not base:
                base = str(c.get("phone") or "").strip() or ("member%d" % idx)
            uname = re.sub(r"[^A-Za-z0-9_]", "", base) or ("member%d" % idx)
            if len(uname) < 3:
                uname = "member%d" % idx
            k = 1
            while uname in used:
                k += 1
                uname = "%s%d" % (uname, k)
            used.add(uname)
            conn.execute(
                "INSERT INTO users (username, pass_hash, role, name, phone, email,"
                " active, created_at) VALUES (?,?,?,?,?,?,1,?)",
                (uname, "", "member", str(c.get("name") or "").strip(),
                 str(c.get("phone") or "").strip(), mail, now))
            print("[迁移] 联系人已并入用户表: %s（无密码，仅接收告警）" % uname)
        conn.commit()

    conn.close()


def query_users(active_only=True):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    sql = "SELECT * FROM users"
    if active_only:
        sql += " WHERE active = 1"
    sql += " ORDER BY CASE role WHEN 'admin' THEN 0 ELSE 1 END, id"
    rows = [dict(r) for r in conn.execute(sql).fetchall()]
    conn.close()
    return rows


def get_user_by_name(username):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM users WHERE username = ?",
                       (username,)).fetchone()
    conn.close()
    return dict(row) if row else None


def get_user_by_id(uid):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    conn.close()
    return dict(row) if row else None


def notify_contacts():
    """告警接收方 = 所有启用且至少有一种联系方式的用户（注册即成为紧急联系人）"""
    out = []
    for u in query_users():
        email = (u.get("email") or "").strip()
        phone = (u.get("phone") or "").strip()
        if not (email or phone):
            continue      # 没有任何联系方式的人不参与告警（例如纯运维管理员）
        out.append({
            "name": u.get("name") or u.get("username") or "",
            "phone": phone,
            "email": email,
            "role": u.get("role") or "member",
        })
    return out




# ============================================================
# 认证与安全
# ============================================================
def ensure_secrets():
    """确保存在会话密钥、API 密钥与初始密码；首次运行自动生成并打印。"""
    cfg = load_config()
    changed = False
    generated = False
    initial = ""

    if not cfg.get("secret_key"):
        cfg["secret_key"] = os.urandom(32).hex()
        changed = True
    if not cfg.get("api_key"):
        cfg["api_key"] = os.urandom(16).hex()
        changed = True
    if not cfg.get("login_pass"):
        initial = os.urandom(4).hex()          # 8 位随机初始密码
        cfg["login_pass"] = generate_password_hash(initial)
        changed = True
        generated = True

    # 注册码：家属注册时必须填写，管理员可在设置页查看与刷新
    new_code = ""
    if not cfg.get("register_code"):
        new_code = os.urandom(4).hex().upper()
        cfg["register_code"] = new_code
        changed = True

    if changed:
        save_config(cfg)

    if new_code:
        print("[认证] 注册码已生成: %s （管理员可在网页「设置」中查看或刷新）" % new_code)

    if generated:
        print("=" * 58)
        print(" 【首次运行】已生成默认登录账号，请记录后尽快修改密码")
        print("   用户名 : %s" % cfg.get("login_user", "admin"))
        print("   密  码 : %s" % initial)
        print("=" * 58)
    print("[认证] 设备接口密钥 (API Key): %s" % cfg["api_key"])
    print("[认证] 设备/桥接请求需携带请求头: X-API-Key: <上面这串>")
    return cfg


def verify_login(username, password):
    """校验用户名与密码（走用户表，支持多账号）"""
    u = get_user_by_name((username or "").strip())
    if not u or not u.get("active"):
        return None
    stored = u.get("pass_hash") or ""
    if not stored:
        return None          # 迁移进来的联系人还没有密码，不能登录
    if check_password_hash(stored, password or ""):
        return u
    return None


def current_user():
    """取当前会话对应的用户记录（已被删除或停用则返回 None）"""
    uid = session.get("uid")
    if not uid:
        return None
    u = get_user_by_id(uid)
    if not u or not u.get("active"):
        return None
    return u


def is_admin():
    u = current_user()
    return bool(u and u.get("role") == "admin")


def session_valid():
    """当前会话是否已登录且未过期。

    ★ 会话版本号的作用：
      Flask 的 Session 数据保存在客户端 Cookie 中（经签名但未加密），
      服务端仅凭 Cookie 无法主动吊销某个会话——
      若 Cookie 被复制，即使原用户退出登录，复制品仍然有效。
      为此引入【服务端会话版本号】：登录 / 退出 / 改密时递增，
      请求时校验 Cookie 内版本号与服务端是否一致，
      不一致即判定失效，从而实现服务端的会话吊销能力。
    """
    if not session.get("logged_in"):
        return False
    ts = session.get("login_time", 0)
    if time.time() - ts > SESSION_LIFETIME:
        session.clear()
        return False
    cfg = load_config()
    if session.get("ver") != cfg.get("session_version", 1):
        session.clear()
        return False
    # 会话必须能对应到一个仍然存在且启用的用户（被删号/停用即失效）
    u = current_user()
    if not session.get("uid") or u is None:
        session.clear()
        return False
    # 个人会话版本：只有本人的密码被修改/主动登出时才失效，
    # 不会因为别人改密码而把全站用户踢下线
    try:
        if int(session.get("uver", 0)) != int(u.get("session_ver") or 1):
            session.clear()
            return False
    except (TypeError, ValueError):
        session.clear()
        return False
    return True


def bump_session_version():
    """递增会话版本号，使所有已下发的会话立即失效"""
    cfg = load_config()
    cfg["session_version"] = int(cfg.get("session_version", 1)) + 1
    save_config(cfg)
    return cfg["session_version"]


def login_required(fn):
    """浏览器页面与前端接口的登录保护"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session_valid():
            if request.path.startswith("/api/"):
                return jsonify(code=401, msg="未登录或会话已过期"), 401
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    """仅管理员可访问：注册码、模式切换、用户管理"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session_valid():
            if request.path.startswith("/api/"):
                return jsonify(code=401, msg="未登录或会话已过期"), 401
            return redirect(url_for("login", next=request.path))
        if not is_admin():
            if request.path.startswith("/api/"):
                return jsonify(code=403, msg="需要管理员权限"), 403
            return redirect(url_for("index"))
        return fn(*args, **kwargs)
    return wrapper


def api_key_required(fn):
    """设备与桥接服务接口的密钥保护"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        cfg = load_config()
        expect = cfg.get("api_key") or ""
        got = (request.headers.get("X-API-Key")
               or request.args.get("key")
               or "")
        if not got:
            body = request.get_json(silent=True) or {}
            got = body.get("_key", "")
        if not expect or got != expect:
            return jsonify(code=403, msg="API Key 无效"), 403
        return fn(*args, **kwargs)
    return wrapper


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 - 跌倒检测监控后台</title>
<style>
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
                     "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
       margin:0; min-height:100vh;
       display:flex; align-items:center; justify-content:center; padding:20px;
       background: radial-gradient(900px 500px at 20% 0%, #3b82f6 0%, transparent 55%),
                   linear-gradient(140deg, #172554 0%, #1e3a8a 55%, #1d4ed8 100%);
       -webkit-font-smoothing: antialiased; }
.box { background:#fff; border-radius:20px; padding:34px 30px; width:100%;
       max-width:380px; box-shadow:0 30px 70px -20px rgba(2,6,23,.65); }
.logo { width:46px; height:46px; margin:0 auto 14px; border-radius:14px;
        display:grid; place-items:center; font-size:22px;
        background: linear-gradient(135deg,#3b82f6,#1d4ed8);
        box-shadow: 0 10px 24px -10px rgba(37,99,235,.9); }
h1 { margin:0 0 6px 0; font-size:20px; color:#111827; text-align:center; font-weight:600; }
.sub { color:#6b7280; font-size:13px; text-align:center; margin-bottom:22px; }
label { display:block; font-size:12.5px; color:#6b7280; margin:0 0 6px; font-weight:500; }
input { width:100%; padding:11px 13px; font-size:14.5px; border:1px solid #dfe4ec;
        border-radius:10px; background:#fbfcfe;
        transition:border-color .15s, box-shadow .15s, background .15s; }
input:focus { outline:none; border-color:#2563eb; background:#fff;
              box-shadow:0 0 0 3px rgba(37,99,235,.14); }
button { width:100%; margin-top:22px; padding:12px; font-size:15.5px; font-weight:500;
         background: linear-gradient(135deg,#3b82f6,#2563eb); color:#fff;
         border:none; border-radius:10px; cursor:pointer;
         box-shadow: 0 10px 22px -10px rgba(37,99,235,.9);
         transition: filter .15s, transform .06s; }
button:hover { filter: brightness(1.06); }
button:active { transform: translateY(1px); }
.err { background:#fff2f0; border:1px solid #ffccc7; color:#cf1322; font-size:13px;
       padding:9px 12px; border-radius:8px; margin-top:16px; }
.foot { text-align:center; color:#aaa; font-size:12px; margin-top:22px; }
</style>
</head>
<body>
<form class="box" method="post">
    <div class="logo">📡</div>
    <h1>跌倒检测监控后台</h1>
    <div class="sub">请输入账号密码登录</div>
    <label>用户名</label>
    <input type="text" name="username" placeholder="请输入用户名" value="{{ user }}"
           autocomplete="username" autofocus>
    <label>密码</label>
    <input type="password" name="password" placeholder="请输入密码"
           autocomplete="current-password">
    {% if error %}<div class="err">{{ error }}</div>{% endif %}
    <button type="submit">登 录</button>
    <div class="foot"><a href="/register" style="color:#2563eb;text-decoration:none;">没有账号？用注册码注册 →</a></div>
    <div class="foot" style="margin-top:6px;">仅授权人员可访问</div>
</form>
</body>
</html>
"""


REGISTER_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>注册 - 跌倒检测监控后台</title>
<style>
* { box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
                     "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
       margin:0; min-height:100vh; display:flex; align-items:center;
       justify-content:center; padding:20px;
       background: radial-gradient(900px 500px at 20% 0%, #3b82f6 0%, transparent 55%),
                   linear-gradient(140deg, #172554 0%, #1e3a8a 55%, #1d4ed8 100%);
       -webkit-font-smoothing: antialiased; }
.box { background:#fff; border-radius:20px; padding:30px 28px; width:100%;
       max-width:420px; box-shadow:0 30px 70px -20px rgba(2,6,23,.65); }
.logo { width:44px; height:44px; margin:0 auto 12px; border-radius:13px;
        display:grid; place-items:center; font-size:21px;
        background: linear-gradient(135deg,#3b82f6,#1d4ed8);
        box-shadow: 0 10px 24px -10px rgba(37,99,235,.9); }
h1 { margin:0 0 6px 0; font-size:19px; color:#111827; text-align:center; font-weight:600; }
.sub { color:#6b7280; font-size:12.5px; text-align:center; margin-bottom:18px; }
label { display:block; font-size:12.5px; color:#6b7280; margin:12px 0 6px; font-weight:500; }
input { width:100%; padding:10px 12px; font-size:14.5px; border:1px solid #dfe4ec;
        border-radius:10px; background:#fbfcfe;
        transition:border-color .15s, box-shadow .15s, background .15s; }
input:focus { outline:none; border-color:#2563eb; background:#fff;
              box-shadow:0 0 0 3px rgba(37,99,235,.14); }
button { width:100%; margin-top:20px; padding:12px; font-size:15px; font-weight:500;
         background: linear-gradient(135deg,#3b82f6,#2563eb); color:#fff; border:none;
         border-radius:10px; cursor:pointer;
         box-shadow: 0 10px 22px -10px rgba(37,99,235,.9); }
button:hover { filter: brightness(1.06); }
.err { background:#fff2f0; border:1px solid #ffccc7; color:#cf1322; font-size:13px;
       padding:9px 12px; border-radius:8px; margin-top:14px; }
.ok { background:#ecfdf5; border:1px solid #a7f3d0; color:#047857; font-size:13px;
      padding:9px 12px; border-radius:8px; margin-top:14px; }
.tip { font-size:11.5px; color:#9ca3af; margin-top:4px; line-height:1.5; }
.foot { text-align:center; font-size:13px; margin-top:20px; }
.foot a { color:#2563eb; text-decoration:none; }
.pair { display:grid; grid-template-columns:1fr 1fr; gap:10px; }
</style>
</head>
<body>
<form class="box" method="post">
    <div class="logo">📝</div>
    <h1>家属注册</h1>
    <div class="sub">注册后即成为紧急联系人，会自动接收跌倒告警</div>

    <label>管理员注册码</label>
    <input type="text" name="code" placeholder="向管理员索取，8 位字符" required
           style="letter-spacing:2px; text-transform:uppercase;">
    <div class="tip">没有注册码无法注册；注册码由管理员在「设置」中查看或刷新。</div>

    <label>用户名</label>
    <input type="text" name="username" value="{{ form.username }}" required
           placeholder="3~20 位字母、数字或下划线">
    <div class="tip">用于登录，注册后不可修改。</div>

    <label>真实姓名</label>
    <input type="text" name="name" value="{{ form.name }}" placeholder="显示在告警记录中">

    <label>手机号</label>
    <input type="text" name="phone" value="{{ form.phone }}" placeholder="11 位，以 1 开头">

    <label>邮箱（接收告警）</label>
    <input type="text" name="email" value="{{ form.email }}" placeholder="例如 abc@qq.com">

    <div class="pair">
        <div>
            <label>密码</label>
            <input type="password" name="password" required placeholder="至少 8 位">
        </div>
        <div>
            <label>确认密码</label>
            <input type="password" name="password2" required placeholder="再输入一次">
        </div>
    </div>
    <div class="tip">密码至少 8 位，且需同时包含字母和数字。</div>

    {% if error %}<div class="err">{{ error }}</div>{% endif %}
    {% if ok %}<div class="ok">{{ ok }}</div>{% endif %}

    <button type="submit">注 册</button>
    <div class="foot"><a href="/login">← 返回登录</a></div>
</form>
</body>
</html>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""
    user = ""
    if request.method == "POST":
        user = (request.form.get("username") or "").strip()
        pwd = request.form.get("password") or ""
        u = verify_login(user, pwd)
        if u:
            session.clear()
            session["logged_in"] = True
            session["uid"] = u["id"]
            session["user"] = u["username"]
            session["role"] = u["role"]
            session["uver"] = u.get("session_ver", 1)
            session["login_time"] = time.time()
            # 记录当前服务端会话版本，用于会话吊销校验
            session["ver"] = load_config().get("session_version", 1)
            session.permanent = True
            nxt = request.args.get("next") or "/"
            if not nxt.startswith("/"):
                nxt = "/"
            return redirect(nxt)
        # 区分「账号不存在/未设密码」和「密码错误」，便于排查
        exist = get_user_by_name(user)
        if exist and not (exist.get("pass_hash") or "").strip():
            error = "该账号尚未设置密码（仅为告警联系人），请联系管理员"
        else:
            error = "用户名或密码错误"
    return render_template_string(LOGIN_HTML, error=error, user=user)


@app.route("/register", methods=["GET", "POST"])
def register():
    """家属注册：必须输入管理员持有的注册码，注册成功即成为告警联系人"""
    error = ""
    ok_msg = ""
    form = {"username": "", "name": "", "phone": "", "email": ""}

    if request.method == "POST":
        form["username"] = (request.form.get("username") or "").strip()
        form["name"] = (request.form.get("name") or "").strip()
        form["phone"] = (request.form.get("phone") or "").strip()
        form["email"] = (request.form.get("email") or "").strip()
        code = (request.form.get("code") or "").strip().upper()
        pwd = request.form.get("password") or ""
        pwd2 = request.form.get("password2") or ""

        cfg = load_config()
        expect = (cfg.get("register_code") or "").upper()
        if not expect:
            error = "管理员尚未启用注册码，请联系管理员在设置中生成"
        elif code != expect:
            error = "注册码不正确"
        elif not USERNAME_RE.match(form["username"]):
            error = "用户名需为 3~20 位字母、数字或下划线"
        elif pwd != pwd2:
            error = "两次输入的密码不一致"
        elif get_user_by_name(form["username"]):
            error = "该用户名已被占用"
        elif form["phone"] and not PHONE_RE.match(form["phone"]):
            error = "手机号格式不正确（应为 11 位，以 1 开头）"
        elif form["email"] and not _valid_email(form["email"]):
            error = "邮箱格式不正确"
        else:
            good, msg = _check_password_strength(pwd)
            if not good:
                error = msg
            else:
                conn = sqlite3.connect(DB_PATH)
                conn.execute(
                    "INSERT INTO users (username, pass_hash, role, name, phone,"
                    " email, active, created_at) VALUES (?,?,?,?,?,?,1,?)",
                    (form["username"], generate_password_hash(pwd), "member",
                     form["name"], form["phone"], form["email"],
                     datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
                conn.commit()
                conn.close()
                add_audit(form["username"], "注册",
                          "姓名=%s 邮箱=%s" % (form["name"] or "-", form["email"] or "-"))
                ok_msg = "注册成功，请返回登录"

    return render_template_string(REGISTER_HTML, error=error, ok=ok_msg,
                                  form=form)


@app.route("/logout")
def logout():
    """退出登录：只让本人所有会话失效，不影响其他用户"""
    u = current_user()
    if u:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE users SET session_ver=COALESCE(session_ver,1)+1 WHERE id=?",
                     (u["id"],))
        conn.commit()
        conn.close()
    session.clear()
    return redirect(url_for("login"))


@app.route("/api/password", methods=["POST"])
@login_required
def api_password():
    """修改当前登录用户自己的密码"""
    data = request.get_json(silent=True) or {}
    old = data.get("old") or ""
    new = data.get("new") or ""
    u = current_user()
    if u is None:
        return jsonify(code=401, msg="会话已失效"), 401
    if not check_password_hash(u.get("pass_hash") or "", old):
        return jsonify(code=1, msg="原密码错误"), 400
    good, msg = _check_password_strength(new)
    if not good:
        return jsonify(code=1, msg=msg), 400
    conn = sqlite3.connect(DB_PATH)
    # 递增本人的会话版本：只让「我自己」的其它会话失效，不影响其他用户
    conn.execute("UPDATE users SET pass_hash=?, session_ver=COALESCE(session_ver,1)+1"
                 " WHERE id=?", (generate_password_hash(new), u["id"]))
    conn.commit()
    conn.close()
    add_audit(u.get("username"), "修改密码", "本人修改了登录密码")
    # 当前会话随之失效，强制重新登录
    session.clear()
    return jsonify(code=0, msg="密码已修改，请重新登录")


@app.route("/api/apikey")
@login_required
def api_apikey():
    """查看设备接口密钥（仅管理员可见）"""
    if not is_admin():
        return jsonify(code=403, msg="需要管理员权限"), 403
    cfg = load_config()
    return jsonify(api_key=cfg.get("api_key", ""))


# ============================================================
# 账户资料 / 用户管理 / 注册码
# ============================================================
def _user_public(u):
    """给前端看的用户信息；密码永远不下发"""
    return {
        "id": u.get("id"),
        "username": u.get("username"),
        "role": u.get("role"),
        "name": u.get("name") or "",
        "phone": u.get("phone") or "",
        "email": u.get("email") or "",
        "active": bool(u.get("active")),
        "created_at": u.get("created_at") or "",
        "has_password": bool((u.get("pass_hash") or "").strip()),
    }


@app.route("/api/me", methods=["GET", "POST"])
@login_required
def api_me():
    """读取/修改自己的资料。成员只能改自己——身份来自会话，天然隔离。"""
    u = current_user()
    if u is None:
        return jsonify(code=401, msg="会话已失效"), 401

    if request.method == "GET":
        return jsonify(code=0, user=_user_public(u))

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", u.get("name") or "")).strip()
    phone = str(data.get("phone", u.get("phone") or "")).strip()
    email = str(data.get("email", u.get("email") or "")).strip()

    if phone and not PHONE_RE.match(phone):
        return jsonify(code=1, msg="手机号格式不正确（11 位，以 1 开头）"), 400
    if email and not _valid_email(email):
        return jsonify(code=1, msg="邮箱格式不正确"), 400

    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE users SET name=?, phone=?, email=? WHERE id=?",
                 (name, phone, email, u["id"]))
    conn.commit()
    conn.close()
    add_audit(u.get("username"), "修改我的资料",
              "姓名=%s 电话=%s 邮箱=%s" % (name or "-", phone or "-", email or "-"))
    return jsonify(code=0, msg="已保存", user=_user_public(get_user_by_id(u["id"])))


@app.route("/api/users", methods=["GET"])
@admin_required
def api_users():
    """管理员：查看全部用户（含已停用，便于重新启用）"""
    return jsonify(code=0, users=[_user_public(u) for u in query_users(active_only=False)])


@app.route("/api/users/save", methods=["POST"])
@admin_required
def api_users_save():
    """管理员：新增或修改任意用户（含重置密码、改角色、停用）"""
    data = request.get_json(silent=True) or {}
    uid = data.get("id")
    username = str(data.get("username", "")).strip()
    name = str(data.get("name", "")).strip()
    phone = str(data.get("phone", "")).strip()
    email = str(data.get("email", "")).strip()
    role = "admin" if data.get("role") == "admin" else "member"
    active = 0 if data.get("active") is False else 1
    pwd = str(data.get("password", "")).strip()

    if phone and not PHONE_RE.match(phone):
        return jsonify(code=1, msg="手机号格式不正确（11 位，以 1 开头）"), 400
    if email and not _valid_email(email):
        return jsonify(code=1, msg="邮箱格式不正确"), 400
    if pwd:
        good, msg = _check_password_strength(pwd)
        if not good:
            return jsonify(code=1, msg=msg), 400

    conn = sqlite3.connect(DB_PATH)
    try:
        if uid:
            u = get_user_by_id(int(uid))
            if not u:
                return jsonify(code=1, msg="用户不存在"), 404
            # 不允许把最后一名启用的管理员降级或停用，否则没人能进后台
            if u["role"] == "admin" and (role != "admin" or not active):
                others = [x for x in query_users()
                          if x["role"] == "admin" and x["id"] != u["id"]]
                if not others:
                    return jsonify(code=1, msg="至少需要保留一名启用状态的管理员"), 400
            conn.execute(
                "UPDATE users SET role=?, name=?, phone=?, email=?, active=? WHERE id=?",
                (role, name, phone, email, active, u["id"]))
            if pwd:
                # 管理员重置他人密码：只让「被重置者」的会话失效
                conn.execute(
                    "UPDATE users SET pass_hash=?, session_ver=COALESCE(session_ver,1)+1"
                    " WHERE id=?",
                    (generate_password_hash(pwd), u["id"]))
        else:
            if not USERNAME_RE.match(username):
                return jsonify(code=1, msg="用户名需为 3~20 位字母、数字或下划线"), 400
            if get_user_by_name(username):
                return jsonify(code=1, msg="该用户名已被占用"), 400
            if not pwd:
                return jsonify(code=1, msg="新增用户必须设置初始密码"), 400
            conn.execute(
                "INSERT INTO users (username, pass_hash, role, name, phone, email,"
                " active, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (username, generate_password_hash(pwd), role, name, phone, email,
                 active, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    finally:
        conn.close()

    me = current_user() or {}
    who = me.get("username") or "-"
    if uid:
        target = get_user_by_id(int(uid)) or {}
        if pwd:
            add_audit(who, "重置密码", "目标=%s" % target.get("username", uid))
        else:
            add_audit(who, "修改用户", "目标=%s 角色=%s 状态=%s" % (
                target.get("username", uid), role, "启用" if active else "停用"))
    else:
        add_audit(who, "新增用户", "目标=%s 角色=%s" % (username, role))
    return jsonify(code=0, msg="已保存", users=[_user_public(u) for u in query_users(active_only=False)])


@app.route("/api/users/delete", methods=["POST"])
@admin_required
def api_users_delete():
    """管理员：删除用户（不能删自己，且必须保留至少一名管理员）"""
    data = request.get_json(silent=True) or {}
    uid = data.get("id")
    me = current_user()
    if not uid:
        return jsonify(code=1, msg="缺少用户 id"), 400
    u = get_user_by_id(int(uid))
    if not u:
        return jsonify(code=1, msg="用户不存在"), 404
    if me and u["id"] == me["id"]:
        return jsonify(code=1, msg="不能删除当前登录的账号"), 400
    if u["role"] == "admin":
        others = [x for x in query_users() if x["role"] == "admin" and x["id"] != u["id"]]
        if not others:
            return jsonify(code=1, msg="至少需要保留一名管理员"), 400
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM users WHERE id=?", (u["id"],))
    conn.commit()
    conn.close()
    add_audit((me or {}).get("username"), "删除用户", "目标=%s" % u.get("username", uid))
    return jsonify(code=0, msg="已删除", users=[_user_public(x) for x in query_users(active_only=False)])


@app.route("/api/register_code", methods=["GET", "POST"])
@admin_required
def api_register_code():
    """管理员：查看注册码（GET）或刷新注册码（POST）。

    GET 时若从未生成过，会自动生成一个——避免出现「注册码为空导致谁都不能注册」
    的死胡同。
    """
    cfg = load_config()
    code = str(cfg.get("register_code") or "").strip()
    if request.method == "POST" or not code:
        cfg["register_code"] = os.urandom(4).hex().upper()
        save_config(cfg)
        add_audit((current_user() or {}).get("username"), "刷新注册码",
                  "新注册码=%s" % cfg["register_code"])
        msg = "注册码已刷新" if request.method == "POST" else "注册码已生成"
        return jsonify(code=0, msg=msg, register_code=cfg["register_code"])
    return jsonify(code=0, register_code=code)


# ============================================================
# 页面
# ============================================================
@app.route("/")
@login_required
def index():
    config = sanitize_config(load_config(), is_admin())
    html = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>跌倒检测监控后台</title>
<style>
* { box-sizing: border-box; }
:root {
    --bg:#f4f6fb; --card:#fff; --line:#e8ecf3; --text:#1f2733; --muted:#7b8798;
    --brand:#2563eb; --brand-dark:#1d4ed8; --ok:#16a34a; --bad:#ef4444;
    --shadow: 0 1px 2px rgba(16,24,40,.04), 0 10px 28px -12px rgba(16,24,40,.16);
}
html, body { margin:0; padding:0; }
body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
                 "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    color: var(--text);
    background: radial-gradient(1100px 460px at 50% -220px, #e6eefc 0%, var(--bg) 62%) fixed;
    padding: 0 16px 40px;
    -webkit-font-smoothing: antialiased;
}
.wrap { max-width: 1180px; margin: 0 auto; }

/* ---------- 顶栏 ---------- */
.topbar {
    position: sticky; top:0; z-index:50;
    display:flex; align-items:center; justify-content:space-between;
    gap:12px; flex-wrap:wrap;
    margin: 0 -16px 18px; padding: 13px 22px;
    background: rgba(255,255,255,.86);
    -webkit-backdrop-filter: blur(12px); backdrop-filter: blur(12px);
    border-bottom: 1px solid var(--line);
}
.brand { display:flex; align-items:center; gap:10px; font-size:17px; font-weight:600; }
.brand .logo {
    width:34px; height:34px; border-radius:10px; display:grid; place-items:center;
    background: linear-gradient(135deg,#3b82f6,#2563eb); color:#fff; font-size:17px;
    box-shadow: 0 6px 14px -6px rgba(37,99,235,.8);
}
.user-box { display:flex; align-items:center; gap:10px; font-size:14px; color:var(--muted); }
.user-box b { color: var(--text); font-weight:600; }
.tag-role { font-size:11.5px; padding:2px 8px; border-radius:20px; margin-left:4px;
    background:#eef2ff; color:#4338ca; }
.tag-role.admin { background:#fef3c7; color:#b45309; }

/* ---------- 卡片 ---------- */
.card {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 16px;
    padding: 18px 20px;
    box-shadow: var(--shadow);
    margin-bottom: 16px;
}
.card-title {
    display:flex; align-items:center; gap:8px;
    margin: 0 0 6px; font-size:15px; font-weight:600; color:var(--text);
}
.hint { color: var(--muted); font-size:12.5px; line-height:1.65; margin:0 0 14px; }
.grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(300px,1fr)); gap:16px; margin-bottom:16px; }
.grid > .card { margin-bottom:0; }

/* ---------- 表单 ---------- */
label { display:block; font-size:12.5px; color:var(--muted); margin:0 0 6px; font-weight:500; }
input[type="text"], input[type="password"], input[type="email"] {
    width:100%; padding:10px 12px; font-size:14.5px; color:var(--text);
    background:#fbfcfe; border:1px solid #dfe4ec; border-radius:10px;
    transition: border-color .15s, box-shadow .15s, background .15s;
}
input:focus { outline:none; border-color:var(--brand); background:#fff;
    box-shadow: 0 0 0 3px rgba(37,99,235,.13); }

/* ---------- 按钮 ---------- */
.btn {
    display:inline-flex; align-items:center; justify-content:center; gap:6px;
    background: var(--brand); color:#fff; border:none; cursor:pointer;
    padding:10px 18px; border-radius:10px; font-size:14.5px; font-weight:500;
    text-decoration:none; line-height:1.2; white-space:nowrap;
    transition: background .15s, transform .06s, box-shadow .15s;
    box-shadow: 0 1px 2px rgba(16,24,40,.06);
}
.btn:hover { background: var(--brand-dark); }
.btn:active { transform: translateY(1px); }
.btn.ghost { background:#fff; color:#374151; border:1px solid #dfe4ec; }
.btn.ghost:hover { background:#f6f8fc; }
.btn.danger { background:var(--bad); }
.btn.danger:hover { background:#dc2626; }
.btn.sm { padding:7px 14px; font-size:13px; border-radius:9px; }
.btn.big { padding:13px 42px; font-size:15.5px; border-radius:12px;
    box-shadow: 0 8px 20px -8px rgba(37,99,235,.75); }

/* ---------- 联系人行 ---------- */
.contact-row {
    display:grid; grid-template-columns: 1.1fr 1fr 1.5fr 1.2fr auto;
    gap:10px; align-items:end;
    padding:14px; margin-bottom:10px;
    background:#fbfcfe; border:1px solid var(--line); border-radius:12px;
}
.contact-row .field { display:flex; flex-direction:column; gap:5px; min-width:0; }
.contact-row .field span { font-size:11.5px; color:var(--muted); }
.contact-row .row-actions { display:flex; align-items:center; gap:8px; padding-bottom:1px; }
.btn-del {
    background:#fff; color:#ef4444; border:1px solid #fecaca;
    padding:9px 14px; border-radius:10px; font-size:13px;
    cursor:pointer; white-space:nowrap; transition: background .15s;
}
.btn-del:hover { background:#fef2f2; }
.tag-main {
    background: linear-gradient(135deg,#f59e0b,#f97316); color:#fff;
    font-size:11.5px; font-weight:500; padding:2px 8px; border-radius:20px;
    white-space:nowrap; display:inline-block; vertical-align:middle;
}

/* ---------- 设备状态 ---------- */
.dev-status { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin:10px 0; }
.dot { width:10px; height:10px; border-radius:50%; background:#cbd5e1; flex:none; }
.dot.on { background: var(--ok); box-shadow: 0 0 0 4px rgba(22,163,74,.16); animation: pulse 2s ease-in-out infinite; }
.dot.off { background: var(--bad); box-shadow: 0 0 0 4px rgba(239,68,68,.14); }
@keyframes pulse { 0%,100% { opacity:1 } 50% { opacity:.4 } }
.dev-name { font-weight:600; font-size:14.5px; }
.dev-meta { color:var(--muted); font-size:12.5px; }
.dev-val {
    font-size:12.5px; color:#4b5563; line-height:1.9;
    background:#f8fafc; border:1px dashed #e2e8f0; border-radius:10px;
    padding:10px 12px; margin-top:10px; min-height:20px;
}

/* ---------- 扫码 ---------- */
.qr-flex { display:flex; align-items:center; gap:18px; flex-wrap:wrap; }
.qr-flex img { width:150px; height:150px; border:1px solid var(--line);
    border-radius:12px; background:#fff; padding:6px; }
.qr-url { font-family: ui-monospace, Consolas, monospace; font-size:13px;
    color:var(--brand); word-break:break-all; line-height:1.6; margin-bottom:12px; }

/* ---------- 表格 ---------- */
.table-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:12px; }
table { width:100%; border-collapse:collapse; min-width:760px; background:#fff; }
th, td { padding:11px 12px; text-align:left; font-size:13.5px;
    border-bottom:1px solid #f1f5f9; vertical-align:top; }
th { background:#f8fafc; color:#475569; font-size:12.5px; font-weight:600; white-space:nowrap; }
tbody tr:last-child td { border-bottom:none; }
tbody tr:hover { background:#f8fbff; }
.badge {
    display:inline-block; padding:3px 10px; border-radius:20px;
    font-size:12px; font-weight:500; white-space:nowrap;
    background:#eef2ff; color:#4338ca;
}
.badge.fall { background:#fee2e2; color:#b91c1c; }
.badge.normal { background:#dcfce7; color:#15803d; }
.badge.pre { background:#fef3c7; color:#b45309; }
.badge.sos { background:#ede9fe; color:#6d28d9; }
.empty { text-align:center; color:#94a3b8; padding:28px; font-size:13.5px; }

/* 通知结果小药丸 */
.ch { display:inline-block; padding:2px 8px; margin:1px 4px 1px 0;
    border-radius:20px; font-size:11.5px; white-space:nowrap; border:1px solid transparent; }
.ch.ok { background:#ecfdf5; color:#047857; border-color:#a7f3d0; }
.ch.fail { background:#fef2f2; color:#b91c1c; border-color:#fecaca; }

/* ---------- 保存条 ---------- */
.save-bar { text-align:center; margin:4px 0 26px; }
#saveMsg { color:var(--ok); margin-left:12px; font-size:14px; font-weight:500; }

/* ---------- 弹层 ---------- */
.mask { position:fixed; inset:0; background:rgba(15,23,42,.45);
    -webkit-backdrop-filter: blur(3px); backdrop-filter: blur(3px);
    z-index:999; align-items:center; justify-content:center; padding:16px; }
.modal { background:#fff; border-radius:16px; padding:24px; width:100%; max-width:380px;
    box-shadow: 0 24px 60px -12px rgba(15,23,42,.5); }
.modal h3 { margin:0 0 6px; font-size:17px; }
.modal-actions { display:flex; justify-content:flex-end; gap:10px; margin-top:20px; }
.modal .field-gap { margin-top:14px; }
.set-sec { border-top:1px solid var(--line); padding-top:14px; margin-top:16px; }
.set-sec:first-of-type { border-top:none; }
.set-title { font-size:14px; font-weight:600; margin-bottom:6px; }
.code-row { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-top:8px; }
.code-row code { font-family: ui-monospace, Consolas, monospace; font-size:19px;
    letter-spacing:4px; background:#f1f5f9; border:1px dashed #cbd5e1;
    border-radius:10px; padding:8px 16px; color:#0f172a; }
.pair-grid { display:grid; grid-template-columns:1fr 1fr; gap:10px 14px; margin-top:6px; }
.notify-list { display:flex; flex-wrap:wrap; gap:10px; }
.notify-chip { display:inline-flex; align-items:center; gap:8px; padding:8px 14px;
    background:#fbfcfe; border:1px solid var(--line); border-radius:12px; font-size:13.5px; }
.notify-chip b { font-weight:600; }
.log-bar { display:flex; justify-content:space-between; align-items:center;
    gap:12px; flex-wrap:wrap; margin-top:6px; }
.tab-group, .range-group { display:flex; gap:6px; flex-wrap:wrap; }
.tab-btn { padding:7px 16px; border-radius:10px; border:1px solid #dfe4ec;
    background:#fff; color:#475569; font-size:13.5px; cursor:pointer; }
.tab-btn.active { background:var(--brand); border-color:var(--brand); color:#fff; }
.range-btn { padding:6px 12px; border-radius:20px; border:1px solid #dfe4ec;
    background:#fff; color:#475569; font-size:12.5px; cursor:pointer; }
.range-btn.active { background:#eef2ff; border-color:#c7d2fe; color:#4338ca; font-weight:500; }
#logTable { min-width:820px; }
#logTable td, #logTable th { padding:9px 10px; font-size:13px; }
/* 顶部指标条 */
.kpi-grid { display:grid; grid-template-columns: repeat(4, 1fr); gap:14px; margin-bottom:16px; }
.kpi { background:#fff; border:1px solid var(--line); border-radius:14px;
    padding:14px 18px; box-shadow: var(--shadow); }
.kpi .k-label { font-size:12.5px; color:var(--muted); margin-bottom:6px; }
.kpi .k-value { font-size:24px; font-weight:600; line-height:1.2; color:var(--text); }
.kpi .k-value small { font-size:13px; font-weight:400; color:var(--muted); margin-left:3px; }
.kpi.alert .k-value { color:#dc2626; }
.kpi.ok .k-value { color:#16a34a; }
/* 最近事件摘要 */
.recent-row { display:flex; align-items:center; gap:12px; padding:9px 0;
    border-bottom:1px solid #f1f5f9; font-size:13.5px; }
.recent-row:last-child { border-bottom:none; }
.recent-time { color:var(--muted); font-size:12.5px; white-space:nowrap;
    font-family: ui-monospace, Consolas, monospace; }
.recent-main { flex:1; min-width:0; }
.recent-empty { color:#94a3b8; font-size:13px; padding:10px 0; }
@media (max-width: 720px) {
    .kpi-grid { grid-template-columns: repeat(2, 1fr); gap:10px; }
    .kpi .k-value { font-size:20px; }
}
.pair-grid label { margin-bottom:4px; }
select { width:100%; padding:10px 12px; font-size:14.5px; color:var(--text);
    background:#fbfcfe; border:1px solid #dfe4ec; border-radius:10px; }
select:focus { outline:none; border-color:var(--brand); background:#fff;
    box-shadow:0 0 0 3px rgba(37,99,235,.13); }
#userTable { min-width:640px; }
#userTable td, #userTable th { padding:9px 10px; font-size:13px; }
#userTable .btn-mini { padding:5px 10px; font-size:12px; border-radius:8px;
    border:1px solid #dfe4ec; background:#fff; color:#374151; cursor:pointer; margin-right:4px; }
#userTable .btn-mini:hover { background:#f6f8fc; }
#userTable .btn-mini.danger { color:#dc2626; border-color:#fecaca; }
@media (max-width: 640px) {
    .pair-grid { grid-template-columns: 1fr; }
    .code-row code { font-size:16px; letter-spacing:3px; }
}

/* ---------- 手机端 ---------- */
@media (max-width: 720px) {
    body { padding: 0 12px 32px; }
    .topbar { margin: 0 -12px 14px; padding: 12px 14px; }
    .brand { font-size:15.5px; }
    .card { padding:15px 16px; border-radius:14px; }
    .grid { grid-template-columns: 1fr; }
    .btn.big { width:100%; }
    .qr-flex img { width:132px; height:132px; }
    .contact-row { grid-template-columns: 1fr 1fr; }
    .contact-row .field.name-field, .contact-row .field.phone-field { grid-column: span 1; }
    .contact-row .field.email-field { grid-column: span 2; }
    .contact-row .row-actions { grid-column: span 2; justify-content:flex-end; }
}
</style>
</head>
<body>
<div class="topbar">
    <div class="brand"><span class="logo">📡</span>跌倒检测监控后台</div>
    <div class="user-box">
        <span>👤 <b>{{ me.name or me.username }}</b>
            <span class="tag-role {{ me.role }}">{{ '管理员' if me.role == 'admin' else '家属' }}</span>
        </span>
        <button type="button" class="btn ghost sm" onclick="openLogBox()">事件日志</button>
        <button type="button" class="btn ghost sm" onclick="openMeBox()">我的资料</button>
        {% if me.role == 'admin' %}
        <button type="button" class="btn ghost sm" onclick="openSetBox()">设置</button>
        {% endif %}
        <button type="button" class="btn ghost sm" onclick="openPwdBox()">修改密码</button>
        <a href="/logout" class="btn danger sm">退出登录</a>
    </div>
</div>
<div class="wrap">
<!-- 顶部指标条 -->
<div class="kpi-grid">
    <div class="kpi alert">
        <div class="k-label">今日告警</div>
        <div class="k-value" id="kpiToday">-<small>次</small></div>
    </div>
    <div class="kpi">
        <div class="k-label">累计告警</div>
        <div class="k-value" id="kpiTotal">-<small>次</small></div>
    </div>
    <div class="kpi">
        <div class="k-label">告警接收人</div>
        <div class="k-value" id="kpiRecv">-<small>人</small></div>
    </div>
    <div class="kpi ok">
        <div class="k-label">设备状态</div>
        <div class="k-value" id="kpiDev" style="font-size:19px;">-</div>
    </div>
</div>
<!-- 修改密码弹层 -->
<div id="pwdMask" class="mask" style="display:none;">
    <div class="modal">
        <h3>修改密码</h3>
        <p class="hint">修改后需使用新密码重新登录。</p>
        <label>原密码</label>
        <input type="password" id="pwdOld" autocomplete="current-password">
        <div class="field-gap">
            <label>新密码（至少 6 位）</label>
            <input type="password" id="pwdNew" autocomplete="new-password">
        </div>
        <div class="field-gap">
            <label>确认新密码</label>
            <input type="password" id="pwdNew2" autocomplete="new-password">
        </div>
        <div id="pwdMsg" style="font-size:13px; margin-top:12px; min-height:18px;"></div>
        <div class="modal-actions">
            <button type="button" class="btn ghost" onclick="closePwdBox()">取消</button>
            <button type="button" class="btn" onclick="submitPwd()">确定修改</button>
        </div>
    </div>
</div>
<!-- 我的资料弹层 -->
<div id="meMask" class="mask" style="display:none;">
    <div class="modal" style="max-width:460px;">
        <h3>我的资料</h3>
        <p class="hint">这里填写的邮箱就是跌倒告警的接收地址。</p>
        <label>姓名</label>
        <input type="text" id="meName" placeholder="真实姓名">
        <div class="field-gap">
            <label>手机号</label>
            <input type="text" id="mePhone" placeholder="11 位，以 1 开头">
        </div>
        <div class="field-gap">
            <label>邮箱（接收告警）</label>
            <input type="text" id="meEmail" placeholder="例如 abc@qq.com">
        </div>
        <div id="meMsg" style="font-size:13px; margin-top:12px; min-height:18px;"></div>
        <div class="modal-actions">
            <button type="button" class="btn ghost" onclick="closeMeBox()">取消</button>
            <button type="button" class="btn" onclick="saveMe()">保存</button>
        </div>
    </div>
</div>
<!-- 设置弹层（仅管理员） -->
<div id="setMask" class="mask" style="display:none;">
    <div class="modal" style="max-width:720px; max-height:88vh; overflow:auto;">
        <h3>系统设置</h3>
        <p class="hint">仅管理员可见。普通家属登录后看不到这个入口。</p>

        <div class="set-sec">
            <div class="set-title">管理员注册码</div>
            <p class="hint">家属注册时必须填写这个码。只有管理员能看到明文，其他人看到 <b>****</b>。</p>
            <div class="code-row">
                <code id="regCode">--------</code>
                <button type="button" class="btn ghost sm" onclick="refreshCode()">刷新注册码</button>
            </div>
            <p class="hint" style="margin-top:6px;">刷新后旧码立即失效，已注册的家属不受影响。</p>
        </div>

        <div class="set-sec">
            <div class="set-title">紧急联系人（即系统用户）</div>
            <p class="hint">这里列出全部账号（含已停用）。<b>停用</b>只是关闭该账号：不再接收告警邮件、无法登录，记录仍保留，可随时“启用”恢复；<b>删除</b>才会真正移除。</p>
            <div class="table-wrap" style="border:none;">
                <table id="userTable">
                    <thead>
                        <tr><th>用户名</th><th>角色</th><th>姓名</th><th>电话</th>
                            <th>邮箱</th><th>状态</th><th>操作</th></tr>
                    </thead>
                    <tbody id="userBody">
                        <tr><td colspan="7" class="empty">加载中...</td></tr>
                    </tbody>
                </table>
            </div>
        </div>

        <div class="set-sec">
            <div class="set-title">新增成员</div>
            <div class="pair-grid">
                <div><label>用户名</label><input type="text" id="nuName" placeholder="3~20 位字母数字"></div>
                <div><label>初始密码</label><input type="password" id="nuPwd" placeholder="至少 8 位含字母数字"></div>
                <div><label>姓名</label><input type="text" id="nuReal" placeholder="真实姓名"></div>
                <div><label>手机号</label><input type="text" id="nuPhone" placeholder="11 位"></div>
                <div><label>邮箱</label><input type="text" id="nuEmail" placeholder="接收告警用"></div>
                <div><label>角色</label>
                    <select id="nuRole">
                        <option value="member">家属（仅改自己）</option>
                        <option value="admin">管理员</option>
                    </select>
                </div>
            </div>
            <div id="nuMsg" style="font-size:13px; margin-top:10px; min-height:18px;"></div>
            <div style="text-align:right; margin-top:8px;">
                <button type="button" class="btn" onclick="addUser()">添加成员</button>
            </div>
        </div>

        <div class="modal-actions">
            <button type="button" class="btn ghost" onclick="closeSetBox()">关闭</button>
        </div>
    </div>
</div>
<!-- 设备状态 + 扫码（并排） -->
<div class="grid">
    <div class="card">
        <div class="card-title">🔌 设备状态</div>
        <div class="dev-status">
            <span class="dot" id="devDot"></span>
            <span class="dev-name" id="devName">-</span>
            <span class="dev-meta" id="devMeta">等待设备上报...</span>
        </div>
        <div class="dev-val" id="devVal"></div>
    </div>
    <div class="card">
        <div class="card-title">📱 手机扫码查看</div>
        <p class="hint">用手机相机或微信扫码即可在手机上打开本页面。</p>
        <div class="qr-flex">
            <img id="qrImg" src="/qr.png" alt="扫码访问二维码">
            <div style="flex:1; min-width:170px;">
                <div class="hint" style="margin-bottom:6px;">当前访问地址</div>
                <div class="qr-url" id="qrUrl"></div>
                <button type="button" class="btn sm" onclick="copyUrl()">复制链接</button>
                <span id="copyMsg" style="color:var(--ok); margin-left:10px; font-size:13px;"></span>
            </div>
        </div>
    </div>
</div>
<!-- 最近告警摘要 -->
<div class="card">
    <div class="card-title">🕐 最近告警</div>
    <p class="hint">这里显示最近 3 条告警；完整记录（含时间筛选与操作审计）在「事件日志」里。</p>
    <div id="recentList"><div class="recent-empty">加载中…</div></div>
    <div style="margin-top:14px;">
        <button type="button" class="btn ghost sm" onclick="openLogBox()">查看全部事件日志</button>
        {% if me.role == 'admin' %}
        <button type="button" class="btn ghost sm" id="testNotifyBtn" onclick="testNotify()"
                style="margin-left:8px;">发送测试通知</button>
        {% endif %}
        <span id="testNotifyMsg" style="font-size:13px; margin-left:8px;"></span>
    </div>
</div>
<!-- 老人住址 -->
<div class="card">
    <div class="card-title">🏠 老人住址</div>
    <p class="hint">跌倒告警时，这个地址会随通知一起发给紧急联系人，请填写被看护人的详细住址。</p>
    <input type="text" id="address" value="{{ cfg.address }}" placeholder="例如：XX市XX区XX街道XX号XX室">
</div>
<!-- 告警接收人（只读展示，真正的维护入口在「我的资料」/「设置」） -->
<div class="card">
    <div class="card-title">📞 告警接收人</div>
    <p class="hint">跌倒时，<b>系统内所有填写了邮箱的账号都会收到告警邮件</b>。
        接收人就是系统用户，注册成功即自动加入。</p>
    <div id="notifyList" class="notify-list"></div>
    <div style="margin-top:12px;">
        <button type="button" class="btn ghost sm" onclick="openMeBox()">编辑我的接收方式</button>
        {% if me.role == 'admin' %}
        <button type="button" class="btn ghost sm" onclick="openSetBox()" style="margin-left:8px;">管理接收人（设置）</button>
        {% endif %}
    </div>
</div>
<div class="save-bar">
    <button class="btn big" onclick="saveConfig()">保存老人住址</button>
    <span id="saveMsg"></span>
</div>
</div>
<!-- 事件日志弹层 -->
<div id="logMask" class="mask" style="display:none;">
    <div class="modal" style="max-width:980px; max-height:88vh; overflow:auto;">
        <h3>事件日志</h3>
        <p class="hint">跌倒事件所有人可见；操作记录（谁注册了、谁修改了什么）仅管理员可见。</p>
        <div class="log-bar">
            <div class="tab-group">
                <button type="button" class="tab-btn active" id="tabEvent"
                        onclick="setLogTab('event')">跌倒事件</button>
                {% if me.role == 'admin' %}
                <button type="button" class="tab-btn" id="tabAudit"
                        onclick="setLogTab('audit')">操作记录</button>
                {% endif %}
            </div>
            <div class="range-group">
                <button type="button" class="range-btn active" data-range="today"
                        onclick="setLogRange('today')">今天</button>
                <button type="button" class="range-btn" data-range="3d"
                        onclick="setLogRange('3d')">近三天</button>
                <button type="button" class="range-btn" data-range="7d"
                        onclick="setLogRange('7d')">近一周</button>
                <button type="button" class="range-btn" data-range="all"
                        onclick="setLogRange('all')">全部</button>
            </div>
        </div>
        <div id="logMsg" class="hint" style="margin:10px 0 8px;"></div>
        <div class="table-wrap">
            <table id="logTable">
                <thead id="logHead"></thead>
                <tbody id="logBody">
                    <tr><td class="empty">加载中...</td></tr>
                </tbody>
            </table>
        </div>
        <div class="modal-actions">
            <button type="button" class="btn ghost" onclick="closeLogBox()">关闭</button>
        </div>
    </div>
</div>
<script>
const cfg = {{ cfg | tojson | safe }};
const PAGE_URL = {{ page_url | tojson | safe }};
const ME = {{ me | tojson | safe }};
function escapeHtml(s) {
    if (s === null || s === undefined) return '';
    return String(s)
        .replace(/&/g,'&amp;')
        .replace(/</g,'&lt;')
        .replace(/>/g,'&gt;')
        .replace(/"/g,'&quot;');
}
// 扫码卡片初始化：二维码内容绑定当前真实访问地址
(function initQr() {
    const img = document.getElementById('qrImg');
    const urlBox = document.getElementById('qrUrl');
    if (urlBox) urlBox.textContent = PAGE_URL;
    if (img) {
        img.src = '/qr.png?url=' + encodeURIComponent(PAGE_URL) + '&t=' + Date.now();
        img.onerror = function () {
            img.alt = '二维码生成失败：请确认服务器已安装 qrcode（pip install qrcode[pil]）';
        };
    }
})();
function copyUrl() {
    const done = function () {
        const m = document.getElementById('copyMsg');
        m.textContent = '✅ 已复制';
        setTimeout(function () { m.textContent = ''; }, 2000);
    };
    if (navigator.clipboard) {
        navigator.clipboard.writeText(PAGE_URL).then(done).catch(function () {});
    } else {
        const ta = document.createElement('textarea');
        ta.value = PAGE_URL;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        document.body.removeChild(ta);
        done();
    }
}
// ---------- 修改密码 ----------
function openPwdBox() {
    document.getElementById('pwdOld').value = '';
    document.getElementById('pwdNew').value = '';
    document.getElementById('pwdNew2').value = '';
    document.getElementById('pwdMsg').textContent = '';
    const el = document.getElementById('pwdMask');
    el.style.display = 'flex';
}
function closePwdBox() {
    document.getElementById('pwdMask').style.display = 'none';
}
function submitPwd() {
    const oldPwd = document.getElementById('pwdOld').value;
    const newPwd = document.getElementById('pwdNew').value;
    const newPwd2 = document.getElementById('pwdNew2').value;
    const msg = document.getElementById('pwdMsg');
    if (!oldPwd || !newPwd) { msg.style.color = '#F44336'; msg.textContent = '请填写完整'; return; }
    if (newPwd.length < 6) { msg.style.color = '#F44336'; msg.textContent = '新密码至少 6 位'; return; }
    if (newPwd !== newPwd2) { msg.style.color = '#F44336'; msg.textContent = '两次输入的新密码不一致'; return; }
    fetch('/api/password', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({old: oldPwd, new: newPwd})
    })
    .then(r => r.json())
    .then(res => {
        if (res.code === 0) {
            msg.style.color = '#4CAF50';
            msg.textContent = '✅ 修改成功，即将跳转到登录页...';
            setTimeout(() => { window.location.href = '/login'; }, 1500);
        } else {
            msg.style.color = '#F44336';
            msg.textContent = '✗ ' + (res.msg || '修改失败');
        }
    })
    .catch(() => { msg.style.color = '#F44336'; msg.textContent = '✗ 请求失败'; });
}
// 告警接收人展示（只读）——真正的维护入口是「我的资料」与「设置」
function renderNotifyList() {
    const box = document.getElementById('notifyList');
    if (!box) return;
    const show = function (list) {
        if (!list.length) {
            box.innerHTML = '<span class="hint">还没有配置接收人</span>';
            return;
        }
        box.innerHTML = list.map(function (u) {
            const chs = [];
            if (u.email) chs.push('<span class="ch ok">邮件</span>');
            if (!chs.length) chs.push('<span class="ch fail">未配接收方式</span>');
            const me = (u.username === ME.username) ? '<span class="tag-main">我</span>' : '';
            return '<span class="notify-chip"><b>' + escapeHtml(u.name || u.username) + '</b>' + me + chs.join('') + '</span>';
        }).join('');
    };
    if (ME.role === 'admin') {
        fetch('/api/users').then(r => r.json()).then(function (res) {
            // 只有“启用”的账号才在告警接收人之列（停用 = 不收告警、不能登录）
            if (res.code === 0) {
                show((res.users || []).filter(function (u) { return u.active !== false; }));
            }
        }).catch(function () {});
    } else {
        show([{name: ME.name, username: ME.username, email: ME.email}]);
    }
}

function saveConfig() {
    const address = document.getElementById('address').value.trim();
    fetch('/api/config', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({address: address})
    })
    .then(r => r.json())
    .then(res => {
        if (res.code === 0) {
            document.getElementById('saveMsg').textContent = '✅ 已保存';
            setTimeout(function () {
                document.getElementById('saveMsg').textContent = '';
            }, 2000);
        } else {
            alert('保存失败：' + res.msg);
        }
    })
    .catch(function () { alert('保存请求失败'); });
}
// 事件类型 → 中文 / 徽章样式（fall=算法判定，sos=老人主动求助）
function typeLabel(t) {
    const map = {fall: '跌倒', sos: '手动求助', pre: '预报警', normal: '正常',
                 cancel: '已取消', unknown: '未知'};
    return map[t] || t;
}
function badgeClassOf(t) {
    if (t === 'fall') return 'fall';
    if (t === 'sos') return 'sos';
    if (t === 'pre') return 'pre';
    if (t === 'normal') return 'normal';
    return '';
}

// 通知结果渲染（邮件 / 短信 / 语音 / 控制台 等各渠道发送状态）
function renderNotify(list) {
    if (!Array.isArray(list) || !list.length) return '<span style="color:#cbd5e1;">-</span>';
    const label = {email: '邮件', sms: '短信', voice: '电话',
                   console: '控制台', none: '未配置'};
    return list.map(function (n) {
        const name = label[n.channel] || n.channel;
        const cls = n.ok ? 'ok' : 'fail';
        const mark = n.ok ? '✓' : '✗';
        return '<span class="ch ' + cls + '" title="' +
            escapeHtml(n.detail || '') + '">' + name + mark + '</span>';
    }).join('');
}
// 状态码 → 中文
// 设备侧一律发 ASCII（normal/pre/fall），中文只在网页端显示。
// 原因：MQTT 报文里含原始非 ASCII 字节会导致 broker 断连（ECONNRESET）。
function stateLabel(s) {
    const map = {normal: '正常', pre: '预报警', fall: '跌倒'};
    if (s === undefined || s === null || s === '') return '';
    return map[s] || s;
}
// 兼容新旧字段名（新版用短名 d/t/x/y/z/m/s 压缩报文，旧版用全称）
function pick(o, short, long) {
    if (o === null || o === undefined) return undefined;
    if (o[short] !== undefined) return o[short];
    return o[long];
}
// 设备在线状态
function loadStatus() {
    fetch('/api/status')
        .then(r => r.json())
        .then(s => {
            const dot = document.getElementById('devDot');
            const name = document.getElementById('devName');
            const meta = document.getElementById('devMeta');
            const val = document.getElementById('devVal');
            dot.className = 'dot ' + (s.online ? 'on' : 'off');
            name.textContent = s.device && s.device !== '-' ? s.device : '未识别设备';
            if (s.seconds_ago === null) {
                meta.textContent = '从未收到数据，请检查设备与桥接服务';
            } else if (s.online) {
                // 在线：显示当前时刻（服务器时间）
                meta.textContent = '在线 · 当前 ' + (s.now_str || '');
            } else {
                // 离线：显示掉线那一刻（最后一次心跳）的具体时刻
                meta.textContent = '离线 · 最后上报 ' +
                    (s.last_seen_str || (s.seconds_ago + ' 秒前'));
            }
            const d = s.last_data;
            if (d && typeof d === 'object') {
                const m = pick(d, 'm', 'mag');
                const x = pick(d, 'x', 'ax');
                const y = pick(d, 'y', 'ay');
                const z = pick(d, 'z', 'az');
                const st = stateLabel(pick(d, 's', 'state'));
                val.textContent = '总加速度 ' + (m !== undefined ? m : '-') +
                    ' g ｜ X ' + (x !== undefined ? x : '-') +
                    ' ｜ Y ' + (y !== undefined ? y : '-') +
                    ' ｜ Z ' + (z !== undefined ? z : '-') +
                    (st ? ' ｜ 状态 ' + st : '');
            } else {
                val.textContent = '';
            }
        })
        .catch(() => {});
}
// ---------- 事件日志（跌倒事件 + 操作审计） ----------
let LOG_TAB = 'event';
let LOG_RANGE = 'today';

function openLogBox() {
    document.getElementById('logMask').style.display = 'flex';
    loadLog();
}
function closeLogBox() {
    document.getElementById('logMask').style.display = 'none';
}
function setLogTab(t) {
    LOG_TAB = t;
    const ev = document.getElementById('tabEvent');
    const au = document.getElementById('tabAudit');
    if (ev) ev.classList.toggle('active', t === 'event');
    if (au) au.classList.toggle('active', t === 'audit');
    loadLog();
}
function setLogRange(r) {
    LOG_RANGE = r;
    document.querySelectorAll('.range-btn').forEach(function (b) {
        b.classList.toggle('active', b.dataset.range === r);
    });
    loadLog();
}

const RANGE_TXT = {today: '今天', '3d': '近三天', '7d': '近一周', all: '全部'};

function loadLog() {
    const head = document.getElementById('logHead');
    const body = document.getElementById('logBody');
    const msg = document.getElementById('logMsg');
    msg.textContent = '加载中…';

    if (LOG_TAB === 'audit') {
        head.innerHTML = '<tr><th>时间</th><th>操作人</th><th>动作</th><th>详情</th></tr>';
        fetch('/api/audit?range=' + LOG_RANGE)
            .then(r => r.json())
            .then(function (list) {
                if (!Array.isArray(list)) {
                    body.innerHTML = '<tr><td colspan="4" class="empty">'
                        + (list.msg || '加载失败') + '</td></tr>';
                    msg.textContent = '';
                    return;
                }
                if (!list.length) {
                    body.innerHTML = '<tr><td colspan="4" class="empty">'
                        + RANGE_TXT[LOG_RANGE] + '没有操作记录</td></tr>';
                } else {
                    body.innerHTML = list.map(function (x) {
                        return '<tr><td style="white-space:nowrap;">' + escapeHtml(x.time) + '</td>'
                            + '<td>' + escapeHtml(x.actor) + '</td>'
                            + '<td><span class="badge normal">' + escapeHtml(x.action) + '</span></td>'
                            + '<td style="word-break:break-all;">' + escapeHtml(x.detail) + '</td></tr>';
                    }).join('');
                }
                msg.textContent = RANGE_TXT[LOG_RANGE] + ' · 共 ' + list.length + ' 条操作记录';
            })
            .catch(function () {
                body.innerHTML = '<tr><td colspan="4" class="empty">加载失败</td></tr>';
                msg.textContent = '';
            });
        return;
    }

    head.innerHTML = '<tr><th>时间</th><th>类型</th><th>通知结果</th><th>地址</th>'
        + '<th>联系人</th><th>电话</th><th>详细内容</th></tr>';
    fetch('/api/events?range=' + LOG_RANGE)
        .then(r => r.json())
        .then(function (list) {
            if (!list.length) {
                body.innerHTML = '<tr><td colspan="7" class="empty">'
                    + RANGE_TXT[LOG_RANGE] + '没有跌倒事件</td></tr>';
                msg.textContent = RANGE_TXT[LOG_RANGE] + ' · 共 0 条跌倒事件';
                return;
            }
            body.innerHTML = list.map(function (item) {
                const typeText = escapeHtml(typeLabel(item.type));
                const badgeClass = badgeClassOf(item.type);
                let addr = '', name = '', phone = '', detail = '';
                if (item.data && typeof item.data === 'object') {
                    addr = escapeHtml(item.data.address || '');
                    name = escapeHtml(item.data.contact_name || '');
                    phone = escapeHtml(item.data.contact_phone || '');
                    if (Array.isArray(item.data.contacts)) {
                        name = item.data.contacts.map(function (x) {
                            return escapeHtml(x.name);
                        }).join('；');
                        phone = item.data.contacts.map(function (x) {
                            return escapeHtml(x.phone);
                        }).join('；');
                    }
                    const copy = Object.assign({}, item.data);
                    delete copy.address;
                    delete copy.contact_name;
                    delete copy.contact_phone;
                    delete copy.contacts;
                    // 波形数组单独处理：不把上千字节的 JSON 塞进"详细内容"列
                    let waveInfo = '';
                    if (Array.isArray(copy.w)) {
                        waveInfo = '<span class="badge normal">波形 ' + copy.w.length + ' 点</span> ';
                        delete copy.w;
                    }
                    if (copy.m !== undefined) { copy.mag = copy.m; delete copy.m; }
                    if (copy.x !== undefined) { copy.ax = copy.x; delete copy.x; }
                    if (copy.y !== undefined) { copy.ay = copy.y; delete copy.y; }
                    if (copy.z !== undefined) { copy.az = copy.z; delete copy.z; }
                    if (copy.t !== undefined) { copy.time = copy.t; delete copy.t; }
                    if (copy.n !== undefined) { copy.count = copy.n; delete copy.n; }
                    detail = waveInfo + escapeHtml(JSON.stringify(copy));
                } else {
                    detail = escapeHtml(item.data);
                }
                return '<tr><td style="white-space:nowrap;">' + escapeHtml(item.time) + '</td>'
                    + '<td><span class="badge ' + badgeClass + '">' + typeText + '</span></td>'
                    + '<td style="font-size:12px;">' + renderNotify(item.notify) + '</td>'
                    + '<td>' + (addr || '-') + '</td><td>' + (name || '-') + '</td>'
                    + '<td>' + (phone || '-') + '</td>'
                    + '<td style="font-size:12px; color:#888; word-break:break-all;">'
                    + detail + '</td></tr>';
            }).join('');
            msg.textContent = RANGE_TXT[LOG_RANGE] + ' · 共 ' + list.length + ' 条跌倒事件';
        })
        .catch(function () {
            body.innerHTML = '<tr><td colspan="7" class="empty">加载失败</td></tr>';
            msg.textContent = '';
        });
}

// ---------- 我的资料 ----------
function openMeBox() {
    document.getElementById('meName').value = ME.name || '';
    document.getElementById('mePhone').value = ME.phone || '';
    document.getElementById('meEmail').value = ME.email || '';
    document.getElementById('meMsg').textContent = '';
    document.getElementById('meMask').style.display = 'flex';
}
function closeMeBox() { document.getElementById('meMask').style.display = 'none'; }
function saveMe() {
    const msg = document.getElementById('meMsg');
    msg.style.color = '#6b7280';
    msg.textContent = '保存中…';
    fetch('/api/me', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            name: document.getElementById('meName').value.trim(),
            phone: document.getElementById('mePhone').value.trim(),
            email: document.getElementById('meEmail').value.trim()
        })
    }).then(r => r.json()).then(res => {
        if (res.code === 0) {
            msg.style.color = '#16a34a'; msg.textContent = '✅ 已保存';
            Object.assign(ME, res.user);
            setTimeout(closeMeBox, 900);
        } else {
            msg.style.color = '#dc2626'; msg.textContent = '✗ ' + res.msg;
        }
    }).catch(() => { msg.style.color = '#dc2626'; msg.textContent = '✗ 请求失败'; });
}

// ---------- 系统设置（管理员） ----------
function openSetBox() {
    document.getElementById('setMask').style.display = 'flex';
    document.getElementById('regCode').textContent = cfg.register_code || '--------';
    loadUsers();
}
function closeSetBox() { document.getElementById('setMask').style.display = 'none'; }

function loadUsers() {
    fetch('/api/users').then(r => r.json()).then(res => {
        if (res.code !== 0) { alert(res.msg); return; }
        renderUsers(res.users || []);
    }).catch(() => {});
}

function renderUsers(list) {
    const body = document.getElementById('userBody');
    if (!list.length) {
        body.innerHTML = '<tr><td colspan="7" class="empty">暂无用户</td></tr>';
        return;
    }
    body.innerHTML = list.map(u => {
        const roleTxt = u.role === 'admin' ? '管理员' : '家属';
        const stateTxt = !u.has_password ? '未设密码' : (u.active ? '启用' : '已停用');
        const stateColor = !u.has_password ? '#b45309' : (u.active ? '#15803d' : '#dc2626');
        const isSelf = u.id === ME.id;
        return `<tr>
            <td>${escapeHtml(u.username)}${isSelf ? ' <span style="color:#2563eb;">(我)</span>' : ''}</td>
            <td>${roleTxt}</td>
            <td>${escapeHtml(u.name) || '-'}</td>
            <td>${escapeHtml(u.phone) || '-'}</td>
            <td style="word-break:break-all;">${escapeHtml(u.email) || '-'}</td>
            <td style="color:${stateColor};">${stateTxt}</td>
            <td style="white-space:nowrap;">
                <button class="btn-mini" onclick="editUser(${u.id})">改资料</button>
                <button class="btn-mini" onclick="resetPwd(${u.id}, '${escapeHtml(u.username)}')">重置密码</button>
                <button class="btn-mini" onclick="toggleUser(${u.id}, ${u.active ? 0 : 1})">${u.active ? '停用' : '启用'}</button>
                ${isSelf ? '' : `<button class="btn-mini danger" onclick="delUser(${u.id}, '${escapeHtml(u.username)}')">删除</button>`}
            </td>
        </tr>`;
    }).join('');
    window._users = list;
}

function _userById(id) { return (window._users || []).find(u => u.id === id); }

function editUser(id) {
    const u = _userById(id);
    if (!u) return;
    const name = prompt('姓名', u.name || '');
    if (name === null) return;
    const phone = prompt('手机号（11 位）', u.phone || '');
    if (phone === null) return;
    const email = prompt('邮箱（接收告警）', u.email || '');
    if (email === null) return;
    fetch('/api/users/save', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id: id, name: name, phone: phone, email: email,
                              role: u.role, active: u.active})
    }).then(r => r.json()).then(res => {
        if (res.code !== 0) { alert(res.msg); return; }
        renderUsers(res.users || []);
        if (id === ME.id) alert('你修改了自己的资料，刷新页面后顶栏姓名会更新');
    });
}

function resetPwd(id, uname) {
    const pwd = prompt('给「' + uname + '」设置新密码（至少 8 位，含字母和数字）');
    if (!pwd) return;
    fetch('/api/users/save', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id: id, role: (_userById(id) || {}).role || 'member',
                              name: (_userById(id) || {}).name || '',
                              phone: (_userById(id) || {}).phone || '',
                              email: (_userById(id) || {}).email || '',
                              active: (_userById(id) || {}).active !== false,
                              password: pwd})
    }).then(r => r.json()).then(res => {
        if (res.code !== 0) { alert(res.msg); return; }
        renderUsers(res.users || []);
        alert('密码已重置');
    });
}

function toggleUser(id, active) {
    const u = _userById(id);
    if (!u) return;
    fetch('/api/users/save', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id: id, role: u.role, name: u.name, phone: u.phone,
                              email: u.email, active: !!active})
    }).then(r => r.json()).then(res => {
        if (res.code !== 0) { alert(res.msg); return; }
        renderUsers(res.users || []);
    });
}

function delUser(id, uname) {
    if (!confirm('确定删除「' + uname + '」？删除后他将不再接收告警。')) return;
    fetch('/api/users/delete', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({id: id})
    }).then(r => r.json()).then(res => {
        if (res.code !== 0) { alert(res.msg); return; }
        renderUsers(res.users || []);
    });
}

function addUser() {
    const msg = document.getElementById('nuMsg');
    msg.style.color = '#6b7280'; msg.textContent = '提交中…';
    fetch('/api/users/save', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            username: document.getElementById('nuName').value.trim(),
            password: document.getElementById('nuPwd').value,
            name: document.getElementById('nuReal').value.trim(),
            phone: document.getElementById('nuPhone').value.trim(),
            email: document.getElementById('nuEmail').value.trim(),
            role: document.getElementById('nuRole').value,
            active: true
        })
    }).then(r => r.json()).then(res => {
        if (res.code !== 0) { msg.style.color = '#dc2626'; msg.textContent = '✗ ' + res.msg; return; }
        msg.style.color = '#16a34a'; msg.textContent = '✅ 已添加';
        ['nuName','nuPwd','nuReal','nuPhone','nuEmail'].forEach(i => document.getElementById(i).value = '');
        renderUsers(res.users || []);
    }).catch(() => { msg.style.color = '#dc2626'; msg.textContent = '✗ 请求失败'; });
}

function refreshCode() {
    if (!confirm('刷新后旧注册码立即失效，确定？')) return;
    fetch('/api/register_code', {method: 'POST'}).then(r => r.json()).then(res => {
        if (res.code !== 0) { alert(res.msg); return; }
        document.getElementById('regCode').textContent = res.register_code;
        cfg.register_code = res.register_code;
    });
}

// ---------- 顶部指标 / 最近告警 ----------
function loadStats() {
    fetch('/api/stats').then(r => r.json()).then(function (s) {
        const set = function (id, val, unit) {
            const el = document.getElementById(id);
            if (el) el.innerHTML = val + (unit ? '<small>' + unit + '</small>' : '');
        };
        set('kpiToday', s.today_fall, '次');
        set('kpiTotal', s.total_fall, '次');
        set('kpiRecv', s.receivers, '人');
        const dev = document.getElementById('kpiDev');
        if (dev) {
            if (s.online) {
                // 在线：后面跟当前时刻 HH:MM
                dev.textContent = '在线 ' + (s.now_str || '').slice(0, 5);
            } else {
                // 离线：后面跟掉线那一刻（最后一次上报）的 HH:MM
                dev.textContent = '离线' + (s.last_seen_str ?
                    ' ' + s.last_seen_str.slice(11, 16) : '');
            }
        }
    }).catch(function () {});
}

function loadRecent() {
    const box = document.getElementById('recentList');
    if (!box) return;
    fetch('/api/events?range=all&limit=3').then(r => r.json()).then(function (list) {
        if (!list.length) {
            box.innerHTML = '<div class="recent-empty">还没有告警记录</div>';
            return;
        }
        box.innerHTML = list.slice(0, 3).map(function (e) {
            const cls = badgeClassOf(e.type);
            const name = typeLabel(e.type);
            const addr = (e.data && e.data.address) ? e.data.address : '';
            return '<div class="recent-row">'
                + '<span class="recent-time">' + escapeHtml(e.time) + '</span>'
                + '<span class="badge ' + cls + '">' + escapeHtml(name) + '</span>'
                + '<span class="recent-main" style="font-size:12.5px; color:#6b7280;'
                + ' overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">'
                + escapeHtml(addr) + '</span>'
                + '<span style="font-size:12px;">' + renderNotify(e.notify) + '</span>'
                + '</div>';
        }).join('');
    }).catch(function () {
        box.innerHTML = '<div class="recent-empty">加载失败</div>';
    });
}

function testNotify() {
    const btn = document.getElementById('testNotifyBtn');
    const msg = document.getElementById('testNotifyMsg');
    if (btn) btn.disabled = true;
    msg.style.color = '#6b7280';
    msg.textContent = '发送中…';
    fetch('/api/test_notify', {method: 'POST'})
        .then(r => r.json())
        .then(function (res) {
            if (res.code !== 0) {
                msg.style.color = '#dc2626';
                msg.textContent = '✗ ' + res.msg;
                return;
            }
            const ok = (res.notify || []).filter(n => n.ok).map(n => n.channel);
            const bad = (res.notify || []).filter(n => !n.ok).map(n => n.channel);
            msg.style.color = bad.length ? '#b45309' : '#16a34a';
            msg.textContent = '成功: ' + (ok.join('/') || '无')
                + (bad.length ? '　失败: ' + bad.join('/') : '');
            loadStats();
        })
        .catch(function () {
            msg.style.color = '#dc2626';
            msg.textContent = '✗ 请求失败';
        })
        .finally(function () {
            if (btn) btn.disabled = false;
        });
}

// 页面初始化
renderNotifyList();
loadStatus();
loadStats();
loadRecent();
// 刷新策略（差异化）：告警相关高频，统计类中频，几乎不变的项低频
setInterval(loadStatus, 1500);          // 设备状态与三轴数据：1.5 秒
setInterval(loadStats, 3000);           // 指标条 4 项：3 秒
setInterval(loadRecent, 3000);          // 最近告警（只取 3 条）：3 秒
setInterval(renderNotifyList, 10000);   // 告警接收人列表：10 秒
// 事件日志面板：仅在面板打开时刷新，避免无谓请求
setInterval(function () {
    const m = document.getElementById('logMask');
    if (m && m.style.display === 'flex') loadLog();
}, 5000);
</script>
</body>
</html>
"""
    # 二维码里放的地址：从外网访问时 request.url_root 天然就是公网地址
    page_url = request.url_root.rstrip("/")
    return render_template_string(html, cfg=config, page_url=page_url,
                                  me=_user_public(current_user() or {}))


# ============================================================
# 二维码：
# ============================================================
@app.route("/qr.png")
@login_required
def qr_png():
    base = request.url_root.rstrip("/")
    target = request.args.get("url") or base
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M
        qr = qrcode.QRCode(version=None, error_correction=ERROR_CORRECT_M,
                           box_size=6, border=2)
        qr.add_data(target)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(buf.getvalue(), mimetype="image/png",
                        headers={"Cache-Control": "no-store"})
    except ImportError:
        return Response(
            "服务端未安装 qrcode，请在云服务器执行：pip install qrcode[pil]",
            status=501, mimetype="text/plain; charset=utf-8")
    except Exception as e:
        return Response("二维码生成失败：%s" % e, status=500,
                        mimetype="text/plain; charset=utf-8")


# ============================================================
# 事件接收接口（云平台 / 桥接服务 上报）
# ============================================================
@app.route("/api/event", methods=["POST"])
@api_key_required
def api_event():
    try:
        payload = request.get_json(force=True, silent=True)
        if not payload:
            return jsonify(code=1, msg="JSON 格式错误"), 400

        event_type = str(payload.get("type", "unknown"))
        info = payload.get("info", {})
        if not isinstance(info, dict):
            info = {}

        # 用服务器上保存的最新配置
        cfg = load_config()
        # 告警接收方 = 用户表里所有启用的用户（注册即成为紧急联系人）
        contacts = notify_contacts()
        main_contact = contacts[0] if contacts else {}
        info["address"] = cfg["address"]
        info["contact_name"] = main_contact.get("name", "")
        info["contact_phone"] = main_contact.get("phone", "")
        # 只把联系人的展示信息写进事件记录：密钥类字段绝不能进数据库，
        # 否则会随着「详细内容」一直显示在网页上
        info["contacts"] = [{"name": c.get("name", ""),
                             "phone": c.get("phone", ""),
                             "email": c.get("email", "")}
                            for c in contacts if isinstance(c, dict)]

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # ---------- 核心：跌倒 / 手动求助 → 发通知 ----------
        # fall = 算法判定跌倒；sos = 老人长按按键主动求助（立即通知，无需确认期）
        notify_list = []
        if event_type in ("fall", "sos"):
            if notify is None:
                print("[通知] 未找到 notify.py，跳过通知", flush=True)
                notify_list = [{"channel": "none", "target": "-", "ok": False,
                                "detail": "notify.py 未加载"}]
            else:
                notify_list = notify.notify_fall(
                    contacts, cfg["address"], now_str,
                    log=lambda m: print(m, flush=True),
                    event_type=event_type)

        # 写入数据库；若表结构缺失则自动重建后重试一次，
        # 避免设备上报因数据库未初始化而失败
        try:
            conn = sqlite3.connect(DB_PATH)
            conn.execute(
                "INSERT INTO events (time, type, data, notify_result) VALUES (?, ?, ?, ?)",
                (now_str, event_type, json.dumps(info, ensure_ascii=False),
                 json.dumps(notify_list, ensure_ascii=False)))
            conn.commit()
            conn.close()
        except sqlite3.Error:
            try:
                conn.close()
            except Exception:
                pass
            init_db()
            conn = sqlite3.connect(DB_PATH)
            conn.execute(
                "INSERT INTO events (time, type, data, notify_result) VALUES (?, ?, ?, ?)",
                (now_str, event_type, json.dumps(info, ensure_ascii=False),
                 json.dumps(notify_list, ensure_ascii=False)))
            conn.commit()
            conn.close()
        return jsonify(code=0, msg="success", time=now_str, notify=notify_list)
    except Exception as e:
        return jsonify(code=1, msg=str(e)), 500


# ============================================================
# 设备心跳接口（mqtt_bridge.py 转发实时数据时调用）
# 不入库，只更新内存状态，用于网页显示「设备在线/离线」
# ============================================================
@app.route("/api/heartbeat", methods=["POST"])
@api_key_required
def api_heartbeat():
    payload = request.get_json(force=True, silent=True) or {}
    # 兼容两种字段名：新版短名 d（压缩报文），旧版 device
    dev = payload.get("device") or payload.get("d") or "unknown"
    device_status["device"] = str(dev)
    now_ts = time.time()
    prev = device_status.get("last_seen") or 0.0
    # 心跳中断超过离线阈值，认为设备刚刚重新上线，重置在线时长起点
    if prev <= 0 or (now_ts - prev) > OFFLINE_AFTER_S:
        device_status["online_since"] = now_ts
    device_status["last_seen"] = now_ts
    payload["_recv"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    device_status["last_data"] = payload
    return jsonify(code=0)


# ============================================================
# 设备在线状态查询（网页轮询）
# ============================================================
@app.route("/api/status")
@login_required
def api_status():
    seen = device_status["last_seen"]
    if seen <= 0:
        online = False
        ago = None
        last_str = ""
    else:
        ago = round(time.time() - seen, 1)
        online = ago <= OFFLINE_AFTER_S
        last_str = datetime.fromtimestamp(seen).strftime("%Y-%m-%d %H:%M:%S")
    return jsonify({
        "online": online,
        "device": device_status["device"],
        "seconds_ago": ago,
        "last_seen_str": last_str,                       # 最后一次心跳的具体时刻
        "now_str": datetime.now().strftime("%H:%M:%S"),  # 服务器当前时间
        "last_data": device_status["last_data"],
    })


# ============================================================
# 事件列表接口（网页用）
# ============================================================
def _range_start(rng):
    """把 today / 3d / 7d 换算成起始时间字符串；all 返回 None"""
    rng = (rng or "all").lower()
    now = datetime.now()
    if rng == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif rng == "3d":
        start = now - timedelta(days=3)
    elif rng == "7d":
        start = now - timedelta(days=7)
    else:
        return None
    return start.strftime("%Y-%m-%d %H:%M:%S")


@app.route("/api/events")
@login_required
def api_events():
    # 健壮性处理：若数据库文件或数据表缺失（首次部署、文件被清理等），
    # 自动重建表结构，避免接口直接返回 500
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("SELECT 1 FROM events LIMIT 1")
    except sqlite3.Error:
        try:
            conn.close()
        except Exception:
            pass
        init_db()
        conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    since = _range_start(request.args.get("range"))
    # 支持 limit：首页“最近告警”只需 3 条，不必每次拉全量 300 条
    try:
        limit = int(request.args.get("limit", 300))
    except (TypeError, ValueError):
        limit = 300
    limit = max(1, min(limit, 300))
    if since:
        rows = conn.execute(
            "SELECT * FROM events WHERE time >= ? ORDER BY id DESC LIMIT ?",
            (since, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    result = []
    for row in rows:
        try:
            data = json.loads(row["data"])
        except Exception:
            data = row["data"]
        try:
            nres = json.loads(row["notify_result"]) if row["notify_result"] else []
        except Exception:
            nres = []
        result.append({
            "id": row["id"],
            "time": row["time"],
            "type": row["type"],
            "data": data,
            "notify": nres,
        })
    return jsonify(result)


# ============================================================
# 操作审计接口（谁注册了、谁改了什么）
# ============================================================
@app.route("/api/audit")
@admin_required
def api_audit():
    since = _range_start(request.args.get("range"))
    try:
        limit = max(1, min(int(request.args.get("limit", 300)), 1000))
    except (TypeError, ValueError):
        limit = 300

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        if since:
            rows = conn.execute(
                "SELECT * FROM audit WHERE time >= ? ORDER BY id DESC LIMIT ?",
                (since, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    except sqlite3.Error:
        init_db()
        rows = []
    conn.close()
    return jsonify([{
        "id": r["id"], "time": r["time"], "actor": r["actor"],
        "action": r["action"], "detail": r["detail"],
    } for r in rows])


# ============================================================
# 概览统计 / 测试通知
# ============================================================
@app.route("/api/stats")
@login_required
def api_stats():
    today = datetime.now().strftime("%Y-%m-%d 00:00:00")
    conn = sqlite3.connect(DB_PATH)
    try:
        # 告警口径 = 算法判定跌倒(fall) + 老人主动求助(sos)
        # （cancel 不入库，不会出现在事件表里）
        today_fall = conn.execute(
            "SELECT COUNT(*) FROM events WHERE type IN ('fall','sos') AND time >= ?",
            (today,)).fetchone()[0]
        total_fall = conn.execute(
            "SELECT COUNT(*) FROM events WHERE type IN ('fall','sos')").fetchone()[0]
        total_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    except sqlite3.Error:
        init_db()
        today_fall = total_fall = total_events = 0
    conn.close()

    receivers = [c for c in notify_contacts() if c.get("email")]
    seen = device_status["last_seen"]
    since = device_status.get("online_since") or 0.0
    online_now = bool(seen > 0 and (time.time() - seen) <= OFFLINE_AFTER_S)
    return jsonify(
        today_fall=today_fall,
        total_fall=total_fall,
        total_events=total_events,
        receivers=len(receivers),
        online=online_now,
        # 已在线时长（秒）：从本次上线算起；离线或无记录时为 None
        uptime=int(time.time() - since) if (online_now and since > 0) else None,
        # 指标卡显示用：当前时刻 / 最后上报时刻（与 /api/status 保持一致）
        now_str=datetime.now().strftime("%H:%M:%S"),
        last_seen_str=(datetime.fromtimestamp(seen).strftime("%Y-%m-%d %H:%M:%S")
                       if seen > 0 else ""),
    )


@app.route("/api/test_notify", methods=["POST"])
@admin_required
def api_test_notify():
    """管理员一键发测试告警：不写事件表，只验证通知通道"""
    if notify is None:
        return jsonify(code=1, msg="notify.py 未加载"), 400
    cfg = load_config()
    contacts = notify_contacts()
    if not contacts:
        return jsonify(code=1, msg="还没有配置任何接收人（去「设置」里加人或填邮箱）"), 400
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    res = notify.notify_fall(contacts, "这是一条测试通知，不是真实告警",
                             now_str, log=lambda m: print(m, flush=True))
    add_audit((current_user() or {}).get("username"), "发送测试通知",
              "渠道=" + ",".join(r.get("channel", "") for r in res))
    return jsonify(code=0, notify=res)


# ============================================================
# 设备配置读取 / 保存
# ============================================================
@app.route("/api/config", methods=["GET", "POST"])
@login_required
def api_config():
    if request.method == "GET":
        return jsonify(sanitize_config(load_config(), is_admin()))

    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify(code=1, msg="请使用 JSON 格式提交"), 400

    cfg = load_config()
    if "address" in payload:
        cfg["address"] = str(payload.get("address", "")).strip()

    if "contacts" in payload:
        cdata = payload.get("contacts")
        if not isinstance(cdata, list) or len(cdata) == 0:
            return jsonify(code=1, msg="至少需要一个紧急联系人"), 400
        old_contacts = cfg.get("contacts") or []
        new_contacts = []
        for idx, c in enumerate(cdata):
            if not isinstance(c, dict):
                continue
            name = str(c.get("name", "")).strip()
            phone = str(c.get("phone", "")).strip()
            email = str(c.get("email", "")).strip()

            if not (name or phone or email):
                continue
            if email and not _valid_email(email):
                return jsonify(code=1, msg="邮箱格式不正确：%s" % email), 400

            new_contacts.append({"name": name, "phone": phone, "email": email})
        if not new_contacts:
            return jsonify(code=1, msg="请至少填写一个有效的紧急联系人"), 400
        cfg["contacts"] = new_contacts

    save_config(cfg)
    if "address" in payload:
        add_audit((current_user() or {}).get("username"), "修改老人住址",
                  cfg.get("address", ""))
    return jsonify(code=0, msg="saved", config=sanitize_config(cfg, is_admin()))


# ============================================================
if __name__ == "__main__":
    init_db()
    # 先生成密钥（含管理员密码），再建用户表并从配置迁移，
    # 否则首次安装时管理员会被迁移成"无密码"，导致谁都登不进去
    _cfg = ensure_secrets()
    init_users()
    app.config["SECRET_KEY"] = _cfg["secret_key"]
    print("=" * 56)
    print(" 跌倒检测监控后台")
    print("=" * 56)
    print(" 数据库  : %s" % DB_PATH)
    print(" 配置文件: %s" % CONFIG_PATH)
    print(" 通知模块: %s" % ("已加载 (notify.py)" if notify else "未加载！"))
    print(" 监听地址: 0.0.0.0:5000（已监听所有网卡，公网可直接访问）")
    print(" 本机访问: http://127.0.0.1:5000")
    print(" 公网访问: http://<服务器公网IP>:5000")
    print("=" * 56)
    app.run(host="0.0.0.0", port=5000, debug=False)

#!/usr/bin/env python3
"""
家护 FamilyGuard · 家庭后端（MVP）

本地运行：
    python server/app.py
    # http://127.0.0.1:8787/healthz

Hostless：
    - 设置环境变量 DATABASE_URL（Hostless PostgreSQL）
    - 设置 FAMILY_TOKEN（家长端/孩子端使用同一个家庭令牌）
    - 启动命令：python app.py
    - 服务会读取 PORT 并绑定 0.0.0.0

数据只保存：允许的应用、锁机状态、临时授权、申请、孩子在线状态。
不保存位置、聊天、相册、浏览记录。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BEIJING_TZ = timezone(timedelta(hours=8))


APP_DIR = os.path.dirname(os.path.abspath(__file__))
SQLITE_PATH = os.environ.get("SQLITE_PATH", os.path.join(APP_DIR, "familyguard.db"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
FAMILY_TOKEN = os.environ.get("FAMILY_TOKEN", "family-demo")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8787"))
MAX_BODY = 1024 * 1024
STATE_LOCK = threading.Lock()

# days 用 Python datetime.weekday()：0=周一 … 6=周日。缺省/空表示每天。
DEFAULT_PLAN = {
    "enabled": True,
    "slots": [
        {"mode": "study", "start": "07:30", "end": "17:30", "days": [0, 1, 2, 3, 4]},
        {"mode": "free", "start": "17:30", "end": "22:00", "days": [0, 1, 2, 3, 4, 5, 6]},
        {"mode": "sleep", "start": "22:00", "end": "07:00", "days": [0, 1, 2, 3, 4, 5, 6]},
    ],
}

DEFAULT_STATE = {
    "allowed": ["com.miui.gallery", "com.android.camera"],
    # 学习时段可用集合。None 表示沿用旧版“按分类推导”的默认值；
    # 家长在家长端操作后写入显式列表，学习时段只认这份列表。
    "studyAllowed": None,
    "locked": False,
    "version": 1,
    "apps": {},           # package -> {"label": str, "category": str}
    "requests": [],       # [{id, package, minutes, reason, status, createdAt, decidedAt, note}]
    "grants": [],         # [{package, expiresAt}]
    "quiet": {"enabled": False, "start": "22:00", "end": "07:00"},
    "installUntil": 0,
    "childName": "孩子的手机",
    "parentAvatar": "妈",
    "parentGreeting": "",
    "uninstall": [],      # [{id, package, label, status, createdAt, doneAt, detail}]
    "cleanup": {"enabled": True, "hour": 3, "lastRun": 0, "lastResult": ""},
    "plan": DEFAULT_PLAN,
    "modeOverride": {"mode": "", "until": 0},
    "grantAllUntil": 0,
    "notice": {"text": "", "at": 0},
    "child": {"lastSeen": 0, "battery": 0, "online": False, "net": ""},
    "updatedAt": int(time.time() * 1000),
}


def app_category(package: str, label: str = "") -> str:
    """Best-effort category used by the 学习/自由 scheduling rules."""
    text = (package + " " + (label or "")).lower()
    rules = [
        ("学习", ["wps", "office", "notes", "note", "calculator", "dictionary", "dict",
                  "homework", "study", "scanner", "email", "阅读", "词典", "笔记", "计算"]),
        ("社交", ["wechat", "tencent.mm", "mobileqq", "qq", "weibo", "sina", "xingin",
                  "xiaohongshu", "social", "微信", "社交"]),
        ("游戏", ["game", "tmgp", "mihoyo", "king", "游戏"]),
        ("娱乐", ["douyin", "aweme", "kuaishou", "gifmaker", "video", "bilibili", "qiyi",
                  "youku", "music", "player", "fm", "read", "dragon", "news", "article",
                  "toutiao", "抖音", "视频", "音乐", "小说", "头条"]),
        ("系统", ["phone", "contacts", "settings", "camera", "gallery", "clock", "calendar",
                  "weather", "market", "security", "dialer", "system"]),
    ]
    for name, keys in rules:
        for key in keys:
            if key in text:
                return name
    return "其他"



def now_ms() -> int:
    return int(time.time() * 1000)


def beijing_now() -> datetime:
    return datetime.now(BEIJING_TZ)


def _parse_min(hhmm):
    try:
        hh, mm = str(hhmm).split(":")
        return int(hh) * 60 + int(mm)
    except Exception:
        return None


def _in_window(minute, start, end):
    if start is None or end is None:
        return False
    if start == end:
        return True
    if start < end:
        return start <= minute < end
    return minute >= start or minute < end


def _slot_has_day(slot, dow):
    days = slot.get("days")
    if not isinstance(days, list) or not days:
        return True  # 旧数据没有 days：默认每天
    try:
        return int(dow) in [int(d) for d in days]
    except Exception:
        return True


def _mode_at(slots, dow, minute):
    """按周几计算某分钟所处的时段；跨午夜时段按开始日生效。

    没有时段时返回 sleep（始终睡眠）；有时段但没有覆盖该分钟（缺口）时返回 free。
    """
    if not slots:
        return "sleep"
    prev = (dow + 6) % 7
    best = None
    best_rank = 0
    for slot in slots or []:
        if not isinstance(slot, dict):
            continue
        start = _parse_min(slot.get("start", ""))
        end = _parse_min(slot.get("end", ""))
        if start is None or end is None:
            continue
        if _slot_has_day(slot, dow):
            applies = True
        elif _slot_has_day(slot, prev) and start > end and minute < end:
            applies = True  # 昨天开始、跨午夜的时段，今天凌晨仍生效
        else:
            applies = False
        if not applies:
            continue
        if _in_window(minute, start, end):
            rank = 3 if slot.get("mode") == "sleep" else 2 if slot.get("mode") == "study" else 1
            if rank > best_rank:
                best_rank = rank
                best = slot.get("mode")
    return best or "free"


def next_boundary_ms(plan) -> int:
    """下一次时段切换（按北京时间的周几计划计算）；手动覆盖在此时结束。"""
    slots = (plan or {}).get("slots", [])
    now = beijing_now()
    cur = _mode_at(slots, now.weekday(), now.hour * 60 + now.minute)
    for i in range(1, 1441):
        t = now + timedelta(minutes=i)
        m = _mode_at(slots, t.weekday(), t.hour * 60 + t.minute)
        if m != cur:
            return int(t.replace(second=0, microsecond=0).timestamp() * 1000)
    return int((now + timedelta(hours=2)).timestamp() * 1000)


def normalize_state(data: dict) -> dict:
    state = dict(DEFAULT_STATE)
    state.update(data or {})
    if not isinstance(state.get("allowed"), list):
        state["allowed"] = []
    raw_study = state.get("studyAllowed")
    if raw_study is None:
        state["studyAllowed"] = None
    elif isinstance(raw_study, list):
        state["studyAllowed"] = sorted({str(p) for p in raw_study if str(p).strip()})
    else:
        state["studyAllowed"] = None
    if not isinstance(state.get("apps"), dict):
        state["apps"] = {}
    if not isinstance(state.get("requests"), list):
        state["requests"] = []
    if not isinstance(state.get("grants"), list):
        state["grants"] = []
    if not isinstance(state.get("child"), dict):
        state["child"] = {"lastSeen": 0, "battery": 0, "online": False}
    if not isinstance(state.get("quiet"), dict):
        state["quiet"] = {"enabled": False, "start": "22:00", "end": "07:00"}
    if not isinstance(state.get("uninstall"), list):
        state["uninstall"] = []
    if not isinstance(state.get("cleanup"), dict):
        state["cleanup"] = {"enabled": True, "hour": 3, "lastRun": 0, "lastResult": ""}
    if not isinstance(state.get("childName"), str) or not state["childName"].strip():
        state["childName"] = "孩子的手机"
    if not isinstance(state.get("parentAvatar"), str) or not state["parentAvatar"].strip():
        state["parentAvatar"] = "妈"
    if not isinstance(state.get("parentGreeting"), str):
        state["parentGreeting"] = ""
    if not isinstance(state.get("plan"), dict) or not isinstance(state.get("plan", {}).get("slots"), list):
        state["plan"] = dict(DEFAULT_PLAN)
    # 旧数据时段没有 days：补成每天，避免升级后“到点不切换”。
    plan_slots = state["plan"].get("slots", [])
    for slot in plan_slots:
        if isinstance(slot, dict) and not isinstance(slot.get("days"), list):
            slot["days"] = [0, 1, 2, 3, 4, 5, 6]
    if not isinstance(state.get("modeOverride"), dict):
        state["modeOverride"] = {"mode": "", "until": 0}
    if not isinstance(state.get("notice"), dict):
        state["notice"] = {"text": "", "at": 0}
    state["installUntil"] = int(state.get("installUntil", 0) or 0)
    state["grantAllUntil"] = int(state.get("grantAllUntil", 0) or 0)
    return state


class Storage:
    """SQLite for local; PostgreSQL when DATABASE_URL exists."""

    def __init__(self) -> None:
        self.pg = bool(DATABASE_URL)

    def _sqlite_conn(self):
        conn = sqlite3.connect(SQLITE_PATH, timeout=10)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS family_state (id INTEGER PRIMARY KEY, data TEXT NOT NULL)"
        )
        return conn

    def load(self) -> dict:
        if self.pg:
            import psycopg  # type: ignore

            with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "CREATE TABLE IF NOT EXISTS family_state (id INTEGER PRIMARY KEY, data JSONB NOT NULL)"
                    )
                    cur.execute("SELECT data FROM family_state WHERE id = 1")
                    row = cur.fetchone()
                    if row:
                        value = row[0]
                        return normalize_state(value if isinstance(value, dict) else json.loads(value))
                    self._pg_save(cur, DEFAULT_STATE)
                    return normalize_state(dict(DEFAULT_STATE))
        conn = self._sqlite_conn()
        try:
            cur = conn.execute("SELECT data FROM family_state WHERE id = 1")
            row = cur.fetchone()
            if row:
                return normalize_state(json.loads(row[0]))
            conn.execute(
                "INSERT INTO family_state (id, data) VALUES (1, ?)",
                (json.dumps(DEFAULT_STATE, ensure_ascii=False),),
            )
            conn.commit()
            return normalize_state(dict(DEFAULT_STATE))
        finally:
            conn.close()

    @staticmethod
    def _pg_save(cur, data: dict) -> None:
        cur.execute(
            "INSERT INTO family_state (id, data) VALUES (1, %s::jsonb) "
            "ON CONFLICT (id) DO UPDATE SET data = EXCLUDED.data",
            (json.dumps(data, ensure_ascii=False),),
        )

    def save(self, data: dict) -> None:
        if self.pg:
            import psycopg  # type: ignore

            with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
                with conn.cursor() as cur:
                    self._pg_save(cur, data)
            return
        conn = self._sqlite_conn()
        try:
            conn.execute(
                "INSERT INTO family_state (id, data) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (json.dumps(data, ensure_ascii=False),),
            )
            conn.commit()
        finally:
            conn.close()


STORAGE = Storage()


def clean_locked(state: dict) -> dict:
    """Remove expired grants and refresh online status. Caller holds STATE_LOCK."""
    now = now_ms()
    state["grants"] = [
        g for g in state.get("grants", [])
        if int(g.get("expiresAt", 0)) > now
    ]
    if int(state.get("installUntil", 0) or 0) <= now:
        state["installUntil"] = 0
    child = state.setdefault("child", {})
    last = int(child.get("lastSeen", 0) or 0)
    child["online"] = (now - last) < 30_000
    return state


def effective_allowed(state: dict) -> list:
    values = set(state.get("allowed", []))
    now = now_ms()
    for grant in state.get("grants", []):
        if int(grant.get("expiresAt", 0)) > now and grant.get("package"):
            values.add(grant["package"])
    return sorted(values)


def study_allowed(state: dict) -> list:
    """学习时段可用的应用。

    家长端写入显式列表后以列表为准；旧数据没有列表时，退回
    “基础允许里的学习/系统工具类应用”这一兼容默认值。
    """
    explicit = state.get("studyAllowed")
    if isinstance(explicit, list):
        return sorted(set(explicit))
    values = []
    for pkg in state.get("allowed", []):
        meta = state.get("apps", {}).get(pkg, {}) or {}
        cat = meta.get("category") or app_category(pkg, meta.get("label", ""))
        if cat in ("学习", "系统"):
            values.append(pkg)
    return sorted(set(values))


def policy_payload(state: dict) -> dict:
    return {
        "ok": True,
        "allowed": effective_allowed(state),
        "baseAllowed": sorted(set(state.get("allowed", []))),
        "studyAllowed": study_allowed(state),
        "locked": bool(state.get("locked", False)),
        "grants": state.get("grants", []),
        "grantAllUntil": int(state.get("grantAllUntil", 0) or 0),
        "plan": state.get("plan", DEFAULT_PLAN),
        "modeOverride": state.get("modeOverride", {"mode": "", "until": 0}),
        "notice": state.get("notice", {"text": "", "at": 0}),
        "quiet": state.get("quiet", {"enabled": False, "start": "22:00", "end": "07:00"}),
        "installUntil": int(state.get("installUntil", 0) or 0),
        "installAllowed": int(state.get("installUntil", 0) or 0) > now_ms(),
        "childName": state.get("childName", ""),
        "parentAvatar": state.get("parentAvatar", "妈"),
        "parentGreeting": state.get("parentGreeting", ""),
        "uninstall": [u for u in state.get("uninstall", []) if u.get("status") == "pending"][:10],
        "cleanup": state.get("cleanup", {"enabled": True, "hour": 3, "lastRun": 0, "lastResult": ""}),
        "version": int(state.get("version", 1)),
        "serverTime": now_ms(),
    }


def state_payload(state: dict) -> dict:
    child = state.get("child", {})
    apps = []
    for pkg, meta in state.get("apps", {}).items():
        meta = meta or {}
        apps.append({
            "package": pkg,
            "label": meta.get("label", pkg),
            "category": meta.get("category") or app_category(pkg, meta.get("label", "")),
            "allowed": pkg in set(state.get("allowed", [])),
        })
    apps.sort(key=lambda a: a["label"])
    return {
        "ok": True,
        "child": {
            "online": bool(child.get("online", False)),
            "lastSeen": int(child.get("lastSeen", 0) or 0),
            "battery": int(child.get("battery", 0) or 0),
            "net": child.get("net", ""),
            "model": child.get("model", ""),
            "android": child.get("android", ""),
            "flags": child.get("flags", {}),
            "currentApp": child.get("currentApp", ""),
        },
        "allowed": sorted(set(state.get("allowed", []))),
        "effectiveAllowed": effective_allowed(state),
        "studyAllowed": study_allowed(state),
        "locked": bool(state.get("locked", False)),
        "grants": state.get("grants", []),
        "grantAllUntil": int(state.get("grantAllUntil", 0) or 0),
        "plan": state.get("plan", DEFAULT_PLAN),
        "modeOverride": state.get("modeOverride", {"mode": "", "until": 0}),
        "notice": state.get("notice", {"text": "", "at": 0}),
        "quiet": state.get("quiet", {"enabled": False, "start": "22:00", "end": "07:00"}),
        "installUntil": int(state.get("installUntil", 0) or 0),
        "installAllowed": int(state.get("installUntil", 0) or 0) > now_ms(),
        "childName": state.get("childName", ""),
        "parentAvatar": state.get("parentAvatar", "妈"),
        "parentGreeting": state.get("parentGreeting", ""),
        "uninstall": sorted(
            state.get("uninstall", []),
            key=lambda u: int(u.get("createdAt", 0)),
            reverse=True,
        )[:30],
        "cleanup": state.get("cleanup", {"enabled": True, "hour": 3, "lastRun": 0, "lastResult": ""}),
        "version": int(state.get("version", 1)),
        "apps": apps,
        "requests": sorted(
            state.get("requests", []),
            key=lambda r: int(r.get("createdAt", 0)),
            reverse=True,
        )[:30],
        "serverTime": now_ms(),
    }


def bump(state: dict) -> None:
    state["version"] = int(state.get("version", 1)) + 1
    state["updatedAt"] = now_ms()


def apps_signature(apps) -> tuple:
    """Stable fingerprint of the child-reported app list (package/label/category)."""
    return tuple(sorted(
        (
            str(pkg),
            str((meta or {}).get("label", pkg)),
            str((meta or {}).get("category", "")),
        )
        for pkg, meta in (apps or {}).items()
    ))


class Handler(BaseHTTPRequestHandler):
    server_version = "FamilyGuard/1.0"

    def log_message(self, fmt, *args):  # noqa: A003
        print("[%s] %s" % (self.log_date_time_string(), fmt % args), flush=True)

    def _json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> bool:
        token = self.headers.get("X-Family-Token", "")
        if token != FAMILY_TOKEN:
            # Allow ?token= for quick curl tests.
            query = parse_qs(urlparse(self.path).query)
            token = (query.get("token") or [""])[0]
        if token != FAMILY_TOKEN:
            self._json(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            self._json(200, {"ok": True, "service": "familyguard", "revision": "foreground-emptyplan-v6", "time": now_ms()})
            return
        if not self._auth():
            return
        with STATE_LOCK:
            state = clean_locked(STORAGE.load())
            if path == "/api/policy":
                self._json(200, policy_payload(state))
                return
            if path == "/api/state":
                self._json(200, state_payload(state))
                return
            if path == "/api/requests":
                self._json(200, {"ok": True, "requests": state.get("requests", [])[-30:]})
                return
        self._json(404, {"ok": False, "error": "not_found"})

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        if not self._auth():
            return
        try:
            body = self._body()
        except Exception as exc:
            self._json(400, {"ok": False, "error": "bad_json", "detail": str(exc)})
            return

        with STATE_LOCK:
            state = clean_locked(STORAGE.load())

            if path == "/api/heartbeat":
                apps = body.get("apps") or []
                new_apps = {
                    str(item.get("package")): {
                        "label": str(item.get("label", item.get("package"))),
                        "category": app_category(
                            str(item.get("package")),
                            str(item.get("label", item.get("package"))),
                        ),
                    }
                    for item in apps
                    if isinstance(item, dict) and item.get("package")
                }
                # 孩子端新装/卸载应用后，家长端应用页必须自动刷新。
                # 只在应用列表真的变化时提升规则版本，避免每次心跳都重绘。
                if apps_signature(state.get("apps", {})) != apps_signature(new_apps):
                    bump(state)
                state["apps"] = new_apps
                state["child"] = {
                    "lastSeen": now_ms(),
                    "battery": int(body.get("battery", 0) or 0),
                    "online": True,
                    "net": str(body.get("net", "") or "")[:20],
                    "model": str(body.get("model", "") or "")[:40],
                    "android": str(body.get("android", "") or "")[:12],
                    "flags": body.get("flags") if isinstance(body.get("flags"), dict) else {},
                    "currentApp": str(body.get("currentApp", "") or "")[:200],
                }
                STORAGE.save(state)
                self._json(200, policy_payload(state))
                return

            if path == "/api/mode":
                mode = str(body.get("mode", "") or "")
                if mode in ("", "auto"):
                    state["modeOverride"] = {"mode": "", "until": 0}
                    bump(state)
                    STORAGE.save(state)
                    self._json(200, {"ok": True, "state": state_payload(state)})
                    return
                if mode not in ("study", "free", "sleep"):
                    self._json(400, {"ok": False, "error": "bad_mode"})
                    return
                until = next_boundary_ms(state.get("plan", DEFAULT_PLAN))
                if until <= now_ms():
                    until = now_ms() + 2 * 3600_000
                state["modeOverride"] = {"mode": mode, "until": until}
                state["notice"] = {"text": "", "at": 0}
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/plan":
                slots = body.get("slots")
                if not isinstance(slots, list):
                    self._json(400, {"ok": False, "error": "bad_slots"})
                    return
                clean = []
                for slot in slots[:32]:
                    if not isinstance(slot, dict):
                        continue
                    mode = str(slot.get("mode", ""))
                    start = str(slot.get("start", ""))
                    end = str(slot.get("end", ""))
                    if mode not in ("study", "free", "sleep"):
                        continue
                    if not (len(start) == 5 and len(end) == 5):
                        continue
                    try:
                        sh, sm = start.split(":")
                        eh, em = end.split(":")
                        int(sh), int(sm), int(eh), int(em)
                    except Exception:
                        continue
                    raw_days = slot.get("days")
                    days = [0, 1, 2, 3, 4, 5, 6]
                    if isinstance(raw_days, list) and raw_days:
                        parsed = []
                        for d in raw_days:
                            try:
                                di = int(d)
                            except (TypeError, ValueError):
                                continue
                            if 0 <= di <= 6 and di not in parsed:
                                parsed.append(di)
                        if parsed:
                            days = sorted(parsed)
                    clean.append({"mode": mode, "start": start, "end": end, "days": days})
                clean.sort(key=lambda s: int(s["start"].split(":")[0]) * 60 + int(s["start"].split(":")[1]))
                state["plan"] = {"enabled": True, "slots": clean}
                # 改了计划就取消手动覆盖，立即按新计划执行。
                state["modeOverride"] = {"mode": "", "until": 0}
                if not state.get("notice"):
                    state["notice"] = {"text": "", "at": 0}
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/grant-all":
                if bool(body.get("enabled", False)):
                    minutes = max(5, min(120, int(body.get("minutes", 30) or 30)))
                    state["grantAllUntil"] = now_ms() + minutes * 60_000
                    state["notice"] = {"text": "家长临时放行全部应用 %d 分钟。" % minutes, "at": now_ms()}
                else:
                    state["grantAllUntil"] = 0
                    state["notice"] = {"text": "家长已结束临时放行。", "at": now_ms()}
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/apps":
                allowed = [str(p) for p in (body.get("allowed") or []) if str(p).strip()]
                state["allowed"] = sorted(set(allowed))
                allowed_set = set(state["allowed"])
                if "studyAllowed" in body:
                    study = [
                        str(p) for p in (body.get("studyAllowed") or [])
                        if str(p).strip() and str(p) in allowed_set
                    ]
                    state["studyAllowed"] = sorted(set(study))
                elif state.get("studyAllowed") is None:
                    # 旧客户端只提交 allowed：把兼容默认值显式化，避免后续
                    # 分类/安装变化导致学习时段规则漂移。
                    state["studyAllowed"] = [
                        p for p in study_allowed(state) if p in allowed_set
                    ]
                else:
                    state["studyAllowed"] = [
                        p for p in state["studyAllowed"] if p in allowed_set
                    ]
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/lock":
                state["locked"] = bool(body.get("locked", False))
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/install":
                if bool(body.get("enabled", False)):
                    minutes = max(5, min(120, int(body.get("minutes", 30) or 30)))
                    state["installUntil"] = now_ms() + minutes * 60_000
                else:
                    state["installUntil"] = 0
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/quiet":
                q = state.setdefault("quiet", {"enabled": False, "start": "22:00", "end": "07:00"})
                q["enabled"] = bool(body.get("enabled", False))
                if isinstance(body.get("start"), str) and len(body["start"]) == 5:
                    q["start"] = body["start"]
                if isinstance(body.get("end"), str) and len(body["end"]) == 5:
                    q["end"] = body["end"]
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/child-name":
                name = str(body.get("name", "") or "").strip()[:30]
                state["childName"] = name or "孩子的手机"
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/parent-profile":
                if "avatar" in body:
                    avatar = str(body.get("avatar", "") or "").strip()[:2]
                    state["parentAvatar"] = avatar or "妈"
                if "greeting" in body:
                    state["parentGreeting"] = str(body.get("greeting", "") or "").strip()[:20]
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/cleanup":
                c = state.setdefault("cleanup", {"enabled": True, "hour": 3, "lastRun": 0, "lastResult": ""})
                if "enabled" in body:
                    c["enabled"] = bool(body.get("enabled"))
                if "hour" in body:
                    try:
                        c["hour"] = max(0, min(23, int(body.get("hour"))))
                    except (TypeError, ValueError):
                        pass
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/cleanup-result":
                c = state.setdefault("cleanup", {"enabled": True, "hour": 3, "lastRun": 0, "lastResult": ""})
                c["lastRun"] = now_ms()
                c["lastResult"] = str(body.get("detail", "") or "")[:200]
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/uninstall":
                package = str(body.get("package", "") or "").strip()
                label = str(body.get("label", "") or "").strip()[:60]
                if not package:
                    self._json(400, {"ok": False, "error": "package_required"})
                    return
                pending = [u for u in state.get("uninstall", []) if u.get("status") == "pending"]
                existing = next((u for u in pending if u.get("package") == package), None)
                if existing is None:
                    existing = {
                        "id": "un_" + str(now_ms()),
                        "package": package,
                        "label": label or package,
                        "status": "pending",
                        "createdAt": now_ms(),
                        "doneAt": 0,
                        "detail": "",
                    }
                    state.setdefault("uninstall", []).append(existing)
                    bump(state)
                    STORAGE.save(state)
                self._json(200, {"ok": True, "item": existing, "state": state_payload(state)})
                return

            if path == "/api/uninstall-result":
                item_id = str(body.get("id", "") or "")
                item = next((u for u in state.get("uninstall", []) if u.get("id") == item_id), None)
                if not item:
                    self._json(404, {"ok": False, "error": "item_not_found"})
                    return
                item["status"] = "done" if body.get("ok") else "failed"
                item["doneAt"] = now_ms()
                item["detail"] = str(body.get("detail", "") or "")[:200]
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

            if path == "/api/request":
                package = str(body.get("package", "") or "").strip()
                minutes = max(5, min(240, int(body.get("minutes", 30) or 30)))
                reason = str(body.get("reason", "") or "")[:200]
                if not package:
                    self._json(400, {"ok": False, "error": "package_required"})
                    return
                # 防重复：同一次“发送申请”被多点/重试时只保留一条待处理记录。
                now = now_ms()
                duplicate = next(
                    (
                        r for r in reversed(state.get("requests", []))
                        if r.get("status") == "pending"
                        and r.get("package") == package
                        and now - int(r.get("createdAt", 0) or 0) < 30_000
                    ),
                    None,
                )
                if duplicate:
                    self._json(200, {"ok": True, "request": duplicate, "duplicate": True})
                    return
                pending = [r for r in state.get("requests", []) if r.get("status") == "pending"]
                if len(pending) >= 5:
                    self._json(429, {"ok": False, "error": "too_many_pending"})
                    return
                req = {
                    "id": "req_" + str(int(time.time() * 1000)) + "_" + str(len(state["requests"])),
                    "package": package,
                    "minutes": minutes,
                    "reason": reason,
                    "status": "pending",
                    "createdAt": now_ms(),
                    "decidedAt": 0,
                    "note": "",
                }
                state.setdefault("requests", []).append(req)
                state["notice"] = {"text": "申请已发送，等待家长回复。", "at": now_ms()}
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "request": req})
                return

            if path == "/api/decision":
                req_id = str(body.get("id", "") or "")
                action = str(body.get("action", "") or "")
                note = str(body.get("note", "") or "")[:200]
                req = next((r for r in state.get("requests", []) if r.get("id") == req_id), None)
                if not req:
                    self._json(404, {"ok": False, "error": "request_not_found"})
                    return
                if req.get("status") != "pending":
                    self._json(409, {"ok": False, "error": "already_decided"})
                    return
                req["decidedAt"] = now_ms()
                req["note"] = note
                label = (state.get("apps", {}).get(req["package"], {}) or {}).get("label", req["package"])
                if action == "approve":
                    minutes = max(5, min(120, int(body.get("minutes", req.get("minutes", 30)) or 30)))
                    req["minutes"] = minutes
                    req["status"] = "approved"
                    state.setdefault("grants", []).append({
                        "id": "grant_" + str(now_ms()),
                        "package": req["package"],
                        "expiresAt": now_ms() + minutes * 60_000,
                    })
                    state["notice"] = {"text": "家长同意了：%s 可用 %d 分钟。" % (label, minutes), "at": now_ms()}
                else:
                    req["status"] = "denied"
                    state["notice"] = {"text": "家长暂未同意这次申请。", "at": now_ms()}
                bump(state)
                STORAGE.save(state)
                self._json(200, {"ok": True, "state": state_payload(state)})
                return

        self._json(404, {"ok": False, "error": "not_found"})


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"FamilyGuard server listening on http://{HOST}:{PORT}", flush=True)
    print(f"storage={'postgres' if DATABASE_URL else 'sqlite'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopping", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

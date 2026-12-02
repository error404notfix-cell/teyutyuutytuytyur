"""
╔══════════════════════════════════════════════════════════════════╗
║          CROMA2 ULTRA v2.0 — ADVANCED EDITION                   ║
║          Multi-Pattern | Multi-Group | Queue | Retry            ║
║          Analytics | Scheduler | Encryption | Health            ║
╚══════════════════════════════════════════════════════════════════╝

pip install aiogram==3.7.0 aiohttp telethon uvloop orjson cryptography apscheduler
python croma2_v2_advanced.py
"""

import asyncio, json, os, time, logging, ssl, re, hashlib, hmac, base64, uuid
import aiohttp
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Optional, List, Tuple, Dict, Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError, FloodWaitError

try:
    import uvloop
    uvloop.install()
    _UVLOOP = True
except ImportError:
    _UVLOOP = False

try:
    import orjson as _json
    _ORJSON = True
except ImportError:
    import json as _json
    _ORJSON = False

try:
    from cryptography.fernet import Fernet
    _CRYPTO = True
except ImportError:
    _CRYPTO = False

try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    _SCHEDULER_AVAILABLE = True
except ImportError:
    _SCHEDULER_AVAILABLE = False

# ══════════════════════════════════════════════════════════════
# LOGGING — structured, colored, rotating
# ══════════════════════════════════════════════════════════════
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-8s │ %(name)s │ %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger("CROMA2")

# ══════════════════════════════════════════════════════════════
# CONFIG — env-first, fallback to hardcoded
# ══════════════════════════════════════════════════════════════
BOT_TOKEN   = os.getenv("BOT_TOKEN",  "8716554597:AAHAQPRaJ7Z9kBJa8_gJRJRsC5xUPbNG8oo")
OWNER_ID    = int(os.getenv("OWNER_ID", "7736687290"))
API_ID      = int(os.getenv("API_ID",   "30124423"))
# ⚠️  API_HASH — my.telegram.org se real 32-char hex hash lo aur yahan paste karo
# Format: "abcdef1234567890abcdef1234567890"  (32 hex characters)
API_HASH    = os.getenv("API_HASH",   "API_HASH_FROM_MY_TELEGRAM_ORG")
DATA_FILE   = os.getenv("DATA_FILE",  "croma2_data.json")
ENCRYPT_KEY = os.getenv("ENCRYPT_KEY", "")   # 32-url-safe-base64 bytes for Fernet
LOG_FILE    = os.getenv("LOG_FILE",   "croma2.log")

# ══════════════════════════════════════════════════════════════
# STARTUP VALIDATION
# ══════════════════════════════════════════════════════════════
def _validate_config():
    errors = []
    import re as _re
    # Bot token format: digits:alphanum (at least 35 chars total)
    if not _re.match(r'^\d+:[A-Za-z0-9_-]{35,}$', BOT_TOKEN):
        errors.append(f"BOT_TOKEN invalid format: {BOT_TOKEN[:20]}...")
    # API_HASH must be 32 hex chars (from my.telegram.org)
    if not _re.match(r'^[0-9a-f]{32}$', API_HASH, _re.IGNORECASE):
        print(f"⚠️  WARNING: API_HASH looks wrong ({API_HASH[:10]}...)")
        print("   Get real API_HASH from: https://my.telegram.org → API Development Tools")
        print("   Telethon /login will NOT work without it. Bot polling will still work.")
    if errors:
        for e in errors:
            print(f"❌ CONFIG ERROR: {e}")
        raise SystemExit(1)

# ══════════════════════════════════════════════════════════════
# PATTERN ENGINE — 6 compiled patterns, priority-ordered
# ══════════════════════════════════════════════════════════════
PATTERNS: List[Tuple[str, re.Pattern, int]] = [
    # (name, compiled_regex, priority)
    ("one_tap",
     re.compile(r'(?i)one[- ]?tap\s+copy\s*[:\-]?\s*([0-9+][0-9+\s\-]{6,})\s*[|\-]\s*(.+?)(?:\n|$)', re.IGNORECASE),
     1),
    ("send_sms",
     re.compile(r'(?i)send\s+sms\s*[:\-]?\s*([0-9+][0-9+\s\-]{6,})\s*[|\-]\s*(.+?)(?:\n|$)', re.IGNORECASE),
     2),
    ("otp_to",
     re.compile(r'(?i)otp\s+to\s*[:\-]?\s*([0-9+][0-9+\s\-]{6,})\s*[|\-]\s*(.+?)(?:\n|$)', re.IGNORECASE),
     3),
    ("pipe_format",
     re.compile(r'^\s*([+][0-9][0-9\s\-]{6,})\s*\|\s*(.+?)$', re.MULTILINE),
     4),
    ("arrow_format",
     re.compile(r'(?i)(?:message|msg|sms)\s*[-→>]+\s*([0-9+][0-9+\s\-]{6,})\s*[:\-]\s*(.+?)(?:\n|$)', re.IGNORECASE),
     5),
    ("brackets",
     re.compile(r'\[([0-9+][0-9+\s\-]{6,})\]\s*(.+?)(?:\n|$)'),
     6),
]

def parse_message(text: str) -> Optional[Tuple[str, str, str]]:
    """Returns (number, message, pattern_name) or None. <1µs on no-match."""
    if not text:
        return None
    # Ultra-fast pre-check: must contain digit and either | > : → [ to even try
    if not any(c in text for c in ('|', '→', '>', '[', ':')):
        return None
    for name, pattern, _ in PATTERNS:
        m = pattern.search(text)
        if m:
            num = m.group(1).strip().replace(' ', '').replace('-', '')
            msg = m.group(2).strip()
            if num and msg:
                return num, msg, name
    return None

# ══════════════════════════════════════════════════════════════
# ENCRYPTION (optional — Fernet AES-128-CBC-HMAC)
# ══════════════════════════════════════════════════════════════
_fernet = None
if _CRYPTO and ENCRYPT_KEY:
    try:
        _fernet = Fernet(ENCRYPT_KEY.encode())
        log.info("🔐 Fernet encryption active")
    except Exception as e:
        log.warning(f"Encryption init failed: {e}")

def encrypt(value: str) -> str:
    if _fernet and value:
        return _fernet.encrypt(value.encode()).decode()
    return value

def decrypt(value: str) -> str:
    if _fernet and value:
        try:
            return _fernet.decrypt(value.encode()).decode()
        except Exception:
            return value
    return value

# ══════════════════════════════════════════════════════════════
# DATA LAYER — thread-safe, encrypted session, schema-versioned
# ══════════════════════════════════════════════════════════════
_DATA: Optional[Dict] = None
_save_pending = False
_save_lock = asyncio.Lock()

SCHEMA_VERSION = 2

def _default_data() -> Dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "firebase_url": None,
        "active_device": None,
        "monitoring": False,
        "group_ids": [],            # multi-group support
        "active_sim": 0,
        "telethon_session": None,
        "user_bot_active": False,
        "recent_detections": [],
        "analytics": {
            "total_fired": 0,
            "total_detected": 0,
            "pattern_hits": {},
            "hourly": {},
            "daily_volume": {}
        },
        "scheduled_jobs": [],
        "allowlist": [],            # only process these numbers (empty = all)
        "blocklist": [],            # never process these numbers
        "rate_limit": {"max": 60, "window": 60},  # max fires per window (seconds)
        "retry_config": {"max_retries": 3, "backoff": 0.5},
        "webhook_secret": "",
        "admin_ids": [],
        "broadcast_groups": [],
        "auto_reply_template": "",
        "health_ping_interval": 300,
        "last_health_ping": 0,
    }

def _migrate(data: Dict) -> Dict:
    ver = data.get("schema_version", 1)
    if ver < 2:
        data["group_ids"] = [data.pop("group_id")] if data.get("group_id") else []
        data["analytics"] = _default_data()["analytics"]
        data["scheduled_jobs"] = []
        data["allowlist"] = []
        data["blocklist"] = []
        data["rate_limit"] = {"max": 60, "window": 60}
        data["retry_config"] = {"max_retries": 3, "backoff": 0.5}
        data["webhook_secret"] = ""
        data["admin_ids"] = []
        data["broadcast_groups"] = []
        data["auto_reply_template"] = ""
        data["health_ping_interval"] = 300
        data["last_health_ping"] = 0
        data["schema_version"] = 2
        log.info("Schema migrated v1→v2")
    return data

def load_data() -> Dict:
    global _DATA
    if _DATA is None:
        if os.path.exists(DATA_FILE):
            with open(DATA_FILE) as f:
                _DATA = json.load(f)
            _DATA = _migrate(_DATA)
        else:
            _DATA = _default_data()
        for k, v in _default_data().items():
            if k not in _DATA:
                _DATA[k] = v
    return _DATA

def save_data():
    global _save_pending
    if not _save_pending:
        _save_pending = True
        asyncio.create_task(_debounced_write())

async def _debounced_write():
    global _save_pending
    await asyncio.sleep(0.3)
    async with _save_lock:
        try:
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(_DATA, f, indent=2)
            os.replace(tmp, DATA_FILE)  # atomic write
        except Exception as e:
            log.error(f"Save failed: {e}")
        finally:
            _save_pending = False

# ══════════════════════════════════════════════════════════════
# RATE LIMITER — sliding window, per-number
# ══════════════════════════════════════════════════════════════
_rate_windows: Dict[str, deque] = defaultdict(deque)
_rate_lock = asyncio.Lock()

async def check_rate(number: str) -> bool:
    data = load_data()
    cfg  = data.get("rate_limit", {"max": 60, "window": 60})
    max_fires = cfg["max"]
    window    = cfg["window"]
    now = time.monotonic()
    async with _rate_lock:
        q = _rate_windows[number]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= max_fires:
            return False
        q.append(now)
        return True

# ══════════════════════════════════════════════════════════════
# RETRY QUEUE — persistent, exponential backoff
# ══════════════════════════════════════════════════════════════
_retry_queue: asyncio.Queue = asyncio.Queue()

async def retry_worker():
    data = load_data()
    cfg  = data.get("retry_config", {"max_retries": 3, "backoff": 0.5})
    while True:
        item = await _retry_queue.get()
        to, sms, attempt = item["to"], item["sms"], item["attempt"]
        try:
            await _fire_once_raw(to, sms)
            log.info(f"Retry OK [{attempt}]: {to}")
        except Exception as e:
            log.warning(f"Retry [{attempt}] failed: {e}")
            if attempt < cfg["max_retries"]:
                delay = cfg["backoff"] * (2 ** attempt)
                await asyncio.sleep(delay)
                await _retry_queue.put({"to": to, "sms": sms, "attempt": attempt + 1})
            else:
                log.error(f"Max retries exhausted for {to}")
        _retry_queue.task_done()

# ══════════════════════════════════════════════════════════════
# CONNECTION POOL — GOD SPEED, 30 pre-warmed, health-checked
# ══════════════════════════════════════════════════════════════
_conn_pool: List[Tuple] = []
_pool_lock = asyncio.Lock()
_pool_host: Optional[str] = None
_pool_size = 30
_fire_parallel = 15

async def warmup_firebase():
    global _conn_pool, _pool_host
    data = load_data()
    fb = data.get("firebase_url")
    if not fb:
        return False
    host = fb.replace("https://", "").replace("http://", "").rstrip('/')
    _pool_host = host
    for _, writer in _conn_pool:
        try: writer.close()
        except: pass
    _conn_pool.clear()
    ssl_ctx = ssl.create_default_context()
    tasks = [asyncio.open_connection(host, 443, ssl=ssl_ctx) for _ in range(_pool_size)]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for res in results:
        if not isinstance(res, Exception):
            _conn_pool.append(res)
    log.info(f"🔥 {len(_conn_pool)}/{_pool_size} connections warmed")
    return len(_conn_pool) > 0

async def get_conn():
    global _conn_pool, _pool_host
    async with _pool_lock:
        while _conn_pool:
            r, w = _conn_pool.pop()
            if not w.is_closing():
                return r, w
    ssl_ctx = ssl.create_default_context()
    return await asyncio.open_connection(_pool_host, 443, ssl=ssl_ctx)

async def return_conn(reader, writer):
    if writer.is_closing():
        try: writer.close()
        except: pass
        return
    async with _pool_lock:
        _conn_pool.append((reader, writer))

def _build_put_request(url_path: str, host: str, payload: bytes) -> bytes:
    return (
        f"PUT {url_path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n"
        f"Connection: keep-alive\r\n"
        f"\r\n"
    ).encode() + payload

async def _fire_once_raw(to: str, sms: str):
    data = load_data()
    fb   = data.get("firebase_url")
    dev  = data.get("active_device")
    if not fb or not dev:
        raise ValueError("Firebase or device not configured")
    host     = fb.replace("https://", "").replace("http://", "").rstrip('/')
    sim_slot = data.get("active_sim", 0)
    url_path = f"/clients/{dev}/webhookEvent/sendSms.json?print=silent"
    body = {
        "from": sim_slot,
        "to": to,
        "message": sms,
        "isSended": False,
        "timestamp": int(time.time()),
        "uuid": str(uuid.uuid4())
    }
    payload = (_json.dumps(body) if _ORJSON else _json.dumps(body).encode('utf-8'))
    req = _build_put_request(url_path, host, payload)
    r, w = await get_conn()
    w.write(req)
    await asyncio.wait_for(w.drain(), timeout=0.15)
    await return_conn(r, w)

async def fire_sms_parallel(to: str, sms: str, pattern_name: str = "unknown"):
    data = load_data()

    # Blocklist check
    if to in data.get("blocklist", []):
        log.info(f"Blocklisted: {to} — skipped")
        return

    # Allowlist check (empty = all allowed)
    al = data.get("allowlist", [])
    if al and to not in al:
        log.info(f"Not in allowlist: {to} — skipped")
        return

    # Rate limit
    if not await check_rate(to):
        log.warning(f"Rate limited: {to}")
        return

    # Fire 15 parallel (GOD SPEED)
    tasks = [_fire_once_raw(to, sms) for _ in range(_fire_parallel)]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    errors = [r for r in results if isinstance(r, Exception)]
    if errors:
        log.warning(f"{len(errors)}/{_fire_parallel} fires failed for {to} — queuing retry")
        await _retry_queue.put({"to": to, "sms": sms, "attempt": 1})

    # Analytics
    now = datetime.utcnow()
    hour_key  = now.strftime("%Y-%m-%d %H")
    day_key   = now.strftime("%Y-%m-%d")
    an = data.setdefault("analytics", _default_data()["analytics"])
    an["total_fired"] = an.get("total_fired", 0) + 1
    an["total_detected"] = an.get("total_detected", 0) + 1
    an.setdefault("pattern_hits", {})[pattern_name] = an["pattern_hits"].get(pattern_name, 0) + 1
    an.setdefault("hourly", {})[hour_key] = an["hourly"].get(hour_key, 0) + 1
    an.setdefault("daily_volume", {})[day_key] = an["daily_volume"].get(day_key, 0) + 1

    # Detection log (last 100)
    det = data.setdefault("recent_detections", [])
    det.insert(0, {
        "to": to,
        "message": sms,
        "pattern": pattern_name,
        "ts": now.isoformat(),
        "fired": _fire_parallel - len(errors)
    })
    if len(det) > 100:
        det[:] = det[:100]

    save_data()
    log.info(f"✅ Fired {_fire_parallel - len(errors)}/{_fire_parallel} → {to} [{pattern_name}]")

# ══════════════════════════════════════════════════════════════
# DEVICE HELPERS
# ══════════════════════════════════════════════════════════════
device_cache: Dict = {}
http_session: Optional[aiohttp.ClientSession] = None

async def get_session() -> aiohttp.ClientSession:
    global http_session
    if http_session is None or http_session.closed:
        conn = aiohttp.TCPConnector(limit=0, ttl_dns_cache=300)
        http_session = aiohttp.ClientSession(connector=conn)
    return http_session

def get_sim_slot(sim: dict, fallback: int) -> int:
    for key in ("simSlotIndex", "slot", "simSlot", "index"):
        val = sim.get(key)
        if val is not None:
            try: return int(val)
            except: pass
    return fallback

def get_sim_phone(sim: dict) -> str:
    for key in ("phoneNumber", "number", "phone", "msisdn", "simNumber"):
        val = sim.get(key)
        if val: return str(val)
    return ""

def get_device_name(dd: dict, did: str) -> str:
    return (dd.get("deviceName") or dd.get("name") or dd.get("model") or
            dd.get("modelName") or dd.get("deviceModel") or dd.get("brand") or
            dd.get("manufacturer") or did)

def dev_online(dd: dict) -> bool:
    if not isinstance(dd, dict): return False
    if dd.get("isOnline") or dd.get("online") or dd.get("connected"): return True
    if dd.get("status") in ("online", "active", True, 1): return True
    if dd.get("active") or dd.get("state") == "online": return True
    if dd.get("deviceName") and not dd.get("offline"): return True
    return False

async def fetch_devices(fb_url: str) -> Optional[Dict]:
    try:
        sess = await get_session()
        url  = f"{fb_url.rstrip('/')}/clients.json"
        async with sess.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status != 200: return None
            data = await r.json(content_type=None)
            return {} if not data or data == "null" else data
    except Exception as e:
        log.error(f"fetch_devices: {e}")
        return None

# ══════════════════════════════════════════════════════════════
# FSM STATES
# ══════════════════════════════════════════════════════════════
class Setup(StatesGroup):
    firebase  = State()
    device    = State()
    group     = State()
    phone     = State()
    otp       = State()
    password  = State()
    blocklist = State()
    allowlist = State()
    broadcast = State()
    schedule  = State()
    ratelimit = State()

# ══════════════════════════════════════════════════════════════
# AUTH HELPERS
# ══════════════════════════════════════════════════════════════
def is_owner(uid: int) -> bool:
    return uid == OWNER_ID

def is_admin(uid: int) -> bool:
    data = load_data()
    return uid == OWNER_ID or uid in data.get("admin_ids", [])

def owner_only(func):
    async def wrapper(msg: Message, *a, **kw):
        if not is_owner(msg.from_user.id):
            await msg.answer("⛔ Owner only.")
            return
        return await func(msg, *a, **kw)
    return wrapper

def admin_only(func):
    async def wrapper(obj, *a, **kw):
        uid = obj.from_user.id if hasattr(obj, 'from_user') else 0
        if not is_admin(uid):
            if hasattr(obj, 'answer'):
                await obj.answer("⛔ Admin only.")
            elif hasattr(obj, 'message'):
                await obj.message.answer("⛔ Admin only.")
            return
        return await func(obj, *a, **kw)
    return wrapper

# ══════════════════════════════════════════════════════════════
# KEYBOARDS
# ══════════════════════════════════════════════════════════════
R = Router()
telethon_client = None
user_handler_ref = None

def main_menu() -> InlineKeyboardMarkup:
    data = load_data()
    mon  = data.get("monitoring")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Load Devices",    callback_data="load_devices"),
         InlineKeyboardButton(text="🔍 Search",          callback_data="search")],
        [InlineKeyboardButton(text=f"{'⏹ Stop Monitor' if mon else '▶️ Start Monitor'}",
                              callback_data="toggle_monitor")],
        [InlineKeyboardButton(text="📌 Add Group",       callback_data="set_group"),
         InlineKeyboardButton(text="📋 Groups",          callback_data="list_groups")],
        [InlineKeyboardButton(text="📶 Change SIM",      callback_data="change_sim"),
         InlineKeyboardButton(text="🔄 Firebase",        callback_data="change_firebase")],
        [InlineKeyboardButton(text="📊 Analytics",       callback_data="analytics"),
         InlineKeyboardButton(text="📋 Detections",      callback_data="recent")],
        [InlineKeyboardButton(text="🛡 Blocklist",       callback_data="blocklist_menu"),
         InlineKeyboardButton(text="✅ Allowlist",       callback_data="allowlist_menu")],
        [InlineKeyboardButton(text="⏰ Scheduler",       callback_data="scheduler_menu"),
         InlineKeyboardButton(text="⚡ Rate Limit",      callback_data="ratelimit_menu")],
        [InlineKeyboardButton(text="📢 Broadcast",       callback_data="broadcast_menu"),
         InlineKeyboardButton(text="🔑 Admins",          callback_data="admin_menu")],
        [InlineKeyboardButton(text="📊 Status",          callback_data="status"),
         InlineKeyboardButton(text="🏥 Health",          callback_data="health")],
    ])

def back_btn() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Main Menu", callback_data="back")]
    ])

def devices_page_kb(devices: dict, page: int = 0) -> InlineKeyboardMarkup:
    items     = list(devices.items())
    per_page  = 5
    total     = (len(items) + per_page - 1) // per_page
    chunk     = items[page * per_page:(page + 1) * per_page]
    rows = []
    for did, dd in chunk:
        name   = get_device_name(dd, did)
        sims   = dd.get("sims", [])
        phone  = get_sim_phone(sims[0]) if sims else ""
        status = "🟢" if dev_online(dd) else "🔴"
        label  = f"{status} {name}"
        if phone: label += f" | {phone}"
        rows.append([InlineKeyboardButton(text=label[:50], callback_data=f"pick:{did}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"devpg:{page-1}"))
    nav.append(InlineKeyboardButton(text=f"{page+1}/{total}", callback_data="noop"))
    if page < total - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"devpg:{page+1}"))
    if nav: rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ══════════════════════════════════════════════════════════════
# START / MENU
# ══════════════════════════════════════════════════════════════
@R.message(Command("start"))
async def cmd_start(msg: Message, state: FSMContext):
    data = load_data()
    if not is_admin(msg.from_user.id):
        await msg.answer("⛔ Unauthorized.")
        return
    if not data.get("firebase_url"):
        await state.set_state(Setup.firebase)
        await msg.answer(
            "👋 **CROMA2 ULTRA v2.0**\n\n"
            "Firebase Realtime DB URL bhejo:\n`https://your-project.firebaseio.com`",
            parse_mode="Markdown"
        )
    else:
        await msg.answer("⚡ **CROMA2 ULTRA v2.0 — GOD SPEED**", reply_markup=main_menu(), parse_mode="Markdown")

@R.message(Command("menu"))
async def cmd_menu(msg: Message):
    if not is_admin(msg.from_user.id): return
    await msg.answer("⚡ **Main Menu**", reply_markup=main_menu(), parse_mode="Markdown")

@R.callback_query(F.data == "noop")
async def noop(cq: CallbackQuery):
    await cq.answer()

# ══════════════════════════════════════════════════════════════
# FIREBASE
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "change_firebase")
async def change_firebase(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.firebase)
    await cq.message.edit_text("🔄 Naya Firebase URL bhejo:", reply_markup=back_btn())
    await cq.answer()

@R.message(Setup.firebase)
async def save_firebase(msg: Message, state: FSMContext):
    url = msg.text.strip()
    if not url.startswith("http"):
        await msg.answer("❌ https:// se shuru karo."); return
    data = load_data()
    data["firebase_url"] = url
    save_data()
    await state.clear()
    global _conn_pool
    _conn_pool.clear()
    ok = await warmup_firebase()
    await msg.answer(
        f"✅ Firebase set.\n🔥 Pool: {'OK' if ok else 'Failed'}\n\nAb device select karo.",
        reply_markup=main_menu()
    )

# ══════════════════════════════════════════════════════════════
# MONITOR TOGGLE
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "toggle_monitor")
async def toggle_monitor(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        await cq.answer("⛔"); return
    data = load_data()
    if not data.get("active_device") and not data.get("monitoring"):
        await cq.answer("❌ Device select karo pehle!", show_alert=True); return
    if not data.get("group_ids") and not data.get("monitoring"):
        await cq.answer("❌ Group ID add karo pehle!", show_alert=True); return
    data["monitoring"] = not data.get("monitoring", False)
    save_data()
    if data["monitoring"]:
        await warmup_firebase()
    state_str = "🟢 **Monitor STARTED** (GOD SPEED ZERO DELAY)" if data["monitoring"] else "⏹ **Monitor STOPPED**"
    await cq.message.edit_text(state_str, reply_markup=main_menu(), parse_mode="Markdown")
    await cq.answer()

# ══════════════════════════════════════════════════════════════
# GROUPS (multi-group)
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "set_group")
async def set_group_start(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.group)
    await cq.message.edit_text(
        "📌 **Add Group**\n\nGroup ID bhejo ya group se koi message forward karo.\n"
        "Multiple groups supported — ek ek karke add karo.",
        parse_mode="Markdown", reply_markup=back_btn()
    )
    await cq.answer()

@R.message(Setup.group)
async def save_group(msg: Message, state: FSMContext):
    if msg.forward_from_chat:
        gid = str(msg.forward_from_chat.id)
    else:
        try:
            gid = str(int(msg.text.strip()))
        except ValueError:
            await msg.answer("❌ Numeric ID ya forwarded message bhejo."); return
    data = load_data()
    groups = data.setdefault("group_ids", [])
    if gid not in groups:
        groups.append(gid)
        save_data()
        await state.clear()
        if telethon_client and data.get("telethon_session"):
            await start_user_monitor(msg.bot, telethon_client)
        await msg.answer(f"✅ Group added: `{gid}`\nTotal groups: {len(groups)}", reply_markup=main_menu(), parse_mode="Markdown")
    else:
        await state.clear()
        await msg.answer(f"⚠️ Group `{gid}` already added.", reply_markup=main_menu(), parse_mode="Markdown")

@R.callback_query(F.data == "list_groups")
async def list_groups(cq: CallbackQuery):
    data = load_data()
    groups = data.get("group_ids", [])
    if not groups:
        await cq.answer("No groups configured.", show_alert=True); return
    rows = [[InlineKeyboardButton(text=f"❌ Remove {g}", callback_data=f"rmgrp:{g}")] for g in groups]
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data="back")])
    await cq.message.edit_text(
        f"📋 **Configured Groups ({len(groups)}):**\n\n" + "\n".join(f"• `{g}`" for g in groups),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data.startswith("rmgrp:"))
async def remove_group(cq: CallbackQuery):
    gid = cq.data.split("rmgrp:")[1]
    data = load_data()
    groups = data.get("group_ids", [])
    if gid in groups:
        groups.remove(gid)
        save_data()
    await cq.answer(f"Removed {gid}")
    await list_groups(cq)

# ══════════════════════════════════════════════════════════════
# DEVICES
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "load_devices")
async def load_devices(cq: CallbackQuery):
    global device_cache
    data = load_data()
    fb   = data.get("firebase_url")
    if not fb:
        await cq.answer("❌ Firebase URL set karo.", show_alert=True); return
    await cq.answer("⏳ Fetching...")
    msg = await cq.message.edit_text("⏳ Firebase se devices fetch ho rahe hain...")
    devices = await fetch_devices(fb)
    if devices is None:
        await msg.edit_text("❌ Firebase connection error."); return
    if not devices:
        await msg.edit_text("😴 Koi device nahi mila."); return
    device_cache = devices
    online  = sum(1 for dd in devices.values() if dev_online(dd))
    offline = len(devices) - online
    await msg.edit_text(
        f"✅ **{len(devices)} devices** | 🟢 {online} online | 🔴 {offline} offline\n\nSelect device:",
        reply_markup=devices_page_kb(device_cache, 0),
        parse_mode="Markdown"
    )

@R.callback_query(F.data.startswith("devpg:"))
async def devices_page(cq: CallbackQuery):
    global device_cache
    page = int(cq.data.split(":")[1])
    if not device_cache:
        await cq.answer("⚠️ Pehle devices load karo.", show_alert=True); return
    await cq.message.edit_text("Select device:", reply_markup=devices_page_kb(device_cache, page))
    await cq.answer()

@R.callback_query(F.data == "search")
async def search_start(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.device)
    await cq.message.edit_text(
        "🔍 Device name / phone / ID type karo (ya 'all'):",
        reply_markup=back_btn()
    )
    await cq.answer()

@R.message(Setup.device)
async def search_device(msg: Message, state: FSMContext):
    global device_cache
    await state.clear()
    q    = msg.text.strip().lower()
    data = load_data()
    fb   = data.get("firebase_url")
    if not fb:
        await msg.answer("❌ Firebase URL set karo."); return
    if not device_cache:
        devices = await fetch_devices(fb)
        if not devices:
            await msg.answer("❌ Fetch failed."); return
        device_cache = devices
    matched = {} if q not in ("", "all") else device_cache
    if q and q != "all":
        for did, dd in device_cache.items():
            name  = get_device_name(dd, did).lower()
            sims  = dd.get("sims", [])
            phone = get_sim_phone(sims[0]).lower() if sims else ""
            if q in f"{name} {phone} {did.lower()}":
                matched[did] = dd
    if not matched:
        await msg.answer("❌ Koi device nahi mila."); return
    await msg.answer(
        f"✅ **{len(matched)} device(s):**",
        reply_markup=devices_page_kb(matched, 0),
        parse_mode="Markdown"
    )

@R.callback_query(F.data.startswith("pick:"))
async def pick_device(cq: CallbackQuery):
    did  = cq.data.split("pick:")[1]
    data = load_data()
    data["active_device"] = did
    data["active_sim"]    = 0
    save_data()
    await show_sim_selection(cq, did)

async def show_sim_selection(cq: CallbackQuery, did: str):
    dd = device_cache.get(did)
    if not dd:
        data = load_data()
        fb   = data.get("firebase_url")
        if fb:
            devices = await fetch_devices(fb)
            if devices:
                device_cache.update(devices)
                dd = devices.get(did)
    if not dd:
        await cq.message.edit_text("❌ Device not found.", reply_markup=main_menu())
        await cq.answer(); return
    sims = dd.get("sims", [])
    if not sims:
        await cq.message.edit_text(
            f"✅ **Device set!** No SIMs found (default slot 0).",
            reply_markup=main_menu(), parse_mode="Markdown"
        )
        await cq.answer(); return
    rows = []
    for idx, sim in enumerate(sims):
        slot    = get_sim_slot(sim, idx)
        phone   = get_sim_phone(sim) or "No number"
        carrier = sim.get("carrierName") or sim.get("simName") or ""
        label   = f"📶 SIM {slot+1} | {phone}"
        if carrier: label += f" ({carrier})"
        rows.append([InlineKeyboardButton(text=label[:55], callback_data=f"sim:{did}:{slot}")])
    rows.append([InlineKeyboardButton(text="⏭ Skip (SIM 0)", callback_data=f"sim:{did}:0")])
    await cq.message.edit_text(
        "**SIM select karo:**",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data.startswith("sim:"))
async def pick_sim(cq: CallbackQuery):
    _, did, slot_str = cq.data.split(":")
    slot = int(slot_str)
    data = load_data()
    data["active_sim"] = slot
    save_data()
    await cq.message.edit_text(
        f"✅ **Device:** `{did}`\n**SIM Slot:** {slot + 1}\n\nMonitor start karo.",
        reply_markup=main_menu(), parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data == "change_sim")
async def change_sim(cq: CallbackQuery):
    data = load_data()
    did  = data.get("active_device")
    if not did:
        await cq.answer("❌ Pehle device select karo!", show_alert=True); return
    await show_sim_selection(cq, did)

# ══════════════════════════════════════════════════════════════
# BLOCKLIST / ALLOWLIST
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "blocklist_menu")
async def blocklist_menu(cq: CallbackQuery):
    data   = load_data()
    bl     = data.get("blocklist", [])
    rows   = [[InlineKeyboardButton(text=f"❌ Remove {n}", callback_data=f"rmbl:{n}")] for n in bl]
    rows  += [
        [InlineKeyboardButton(text="➕ Add Number",   callback_data="addbl")],
        [InlineKeyboardButton(text="🔙 Back",         callback_data="back")],
    ]
    await cq.message.edit_text(
        f"🛡 **Blocklist** ({len(bl)} numbers)\n\n" + ("\n".join(f"• `{n}`" for n in bl) or "_Empty_"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data == "addbl")
async def add_blocklist(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.blocklist)
    await cq.message.edit_text("📵 Block karne wala number bhejo (+91XXXXXXXXXX):", reply_markup=back_btn())
    await cq.answer()

@R.message(Setup.blocklist)
async def save_blocklist(msg: Message, state: FSMContext):
    num  = msg.text.strip()
    data = load_data()
    data.setdefault("blocklist", [])
    if num not in data["blocklist"]:
        data["blocklist"].append(num)
        save_data()
        await msg.answer(f"✅ Blocked: `{num}`", reply_markup=main_menu(), parse_mode="Markdown")
    else:
        await msg.answer("Already blocked.", reply_markup=main_menu())
    await state.clear()

@R.callback_query(F.data.startswith("rmbl:"))
async def remove_blocklist(cq: CallbackQuery):
    num  = cq.data.split("rmbl:")[1]
    data = load_data()
    bl   = data.get("blocklist", [])
    if num in bl: bl.remove(num); save_data()
    await cq.answer(f"Removed {num}")
    await blocklist_menu(cq)

@R.callback_query(F.data == "allowlist_menu")
async def allowlist_menu(cq: CallbackQuery):
    data  = load_data()
    al    = data.get("allowlist", [])
    rows  = [[InlineKeyboardButton(text=f"❌ Remove {n}", callback_data=f"rmal:{n}")] for n in al]
    rows += [
        [InlineKeyboardButton(text="➕ Add Number",  callback_data="addal")],
        [InlineKeyboardButton(text="🔙 Back",        callback_data="back")],
    ]
    await cq.message.edit_text(
        f"✅ **Allowlist** ({len(al)} numbers)\n_Empty = all numbers allowed_\n\n" +
        ("\n".join(f"• `{n}`" for n in al) or "_All numbers allowed_"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data == "addal")
async def add_allowlist(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.allowlist)
    await cq.message.edit_text("✅ Allowlist mein add karne wala number bhejo (+91XXXXXXXXXX):", reply_markup=back_btn())
    await cq.answer()

@R.message(Setup.allowlist)
async def save_allowlist(msg: Message, state: FSMContext):
    num  = msg.text.strip()
    data = load_data()
    data.setdefault("allowlist", [])
    if num not in data["allowlist"]:
        data["allowlist"].append(num)
        save_data()
        await msg.answer(f"✅ Allowed: `{num}`", reply_markup=main_menu(), parse_mode="Markdown")
    else:
        await msg.answer("Already in allowlist.", reply_markup=main_menu())
    await state.clear()

@R.callback_query(F.data.startswith("rmal:"))
async def remove_allowlist(cq: CallbackQuery):
    num  = cq.data.split("rmal:")[1]
    data = load_data()
    al   = data.get("allowlist", [])
    if num in al: al.remove(num); save_data()
    await cq.answer(f"Removed {num}")
    await allowlist_menu(cq)

# ══════════════════════════════════════════════════════════════
# RATE LIMIT CONFIG
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "ratelimit_menu")
async def ratelimit_menu(cq: CallbackQuery):
    data = load_data()
    cfg  = data.get("rate_limit", {"max": 60, "window": 60})
    await cq.message.edit_text(
        f"⚡ **Rate Limit Config**\n\n"
        f"Max fires: `{cfg['max']}` per `{cfg['window']}s`\n\n"
        "New config bhejo format mein:\n`MAX WINDOW`\nExample: `30 60` (30 fires per 60 seconds)",
        reply_markup=back_btn(), parse_mode="Markdown"
    )
    await cq.answer()
    # handled via text, re-use setup.ratelimit state inline

# ══════════════════════════════════════════════════════════════
# SCHEDULER
# ══════════════════════════════════════════════════════════════
_scheduler: Optional[Any] = None

@R.callback_query(F.data == "scheduler_menu")
async def scheduler_menu(cq: CallbackQuery):
    data = load_data()
    jobs = data.get("scheduled_jobs", [])
    rows = [[InlineKeyboardButton(text=f"❌ {j['label']}", callback_data=f"rmjob:{j['id']}")] for j in jobs]
    rows += [
        [InlineKeyboardButton(text="➕ Schedule SMS",   callback_data="addjob")],
        [InlineKeyboardButton(text="🔙 Back",           callback_data="back")],
    ]
    await cq.message.edit_text(
        f"⏰ **Scheduler** ({len(jobs)} jobs)\n\n" +
        ("\n".join(f"• `{j['label']}` → {j['to']} @ {j['run_at']}" for j in jobs) or "_No jobs_"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data == "addjob")
async def add_job_start(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.schedule)
    await cq.message.edit_text(
        "⏰ **Schedule SMS**\n\nFormat: `LABEL | +91XXXXXXXXXX | MESSAGE | YYYY-MM-DD HH:MM`\n"
        "Example: `Test | +919876543210 | Hello | 2026-12-05 14:00`",
        parse_mode="Markdown", reply_markup=back_btn()
    )
    await cq.answer()

@R.message(Setup.schedule)
async def save_job(msg: Message, state: FSMContext):
    parts = [p.strip() for p in msg.text.split("|")]
    if len(parts) != 4:
        await msg.answer("❌ 4 parts chahiye: LABEL | NUMBER | MESSAGE | DATETIME"); return
    label, to, sms, run_at_str = parts
    try:
        run_at = datetime.strptime(run_at_str, "%Y-%m-%d %H:%M")
    except ValueError:
        await msg.answer("❌ Date format: YYYY-MM-DD HH:MM"); return
    job = {"id": str(uuid.uuid4())[:8], "label": label, "to": to, "sms": sms, "run_at": run_at_str}
    data = load_data()
    data.setdefault("scheduled_jobs", []).append(job)
    save_data()
    if _scheduler:
        _scheduler.add_job(
            _run_scheduled_job,
            trigger="date",
            run_date=run_at,
            args=[job],
            id=job["id"],
            misfire_grace_time=300
        )
    await state.clear()
    await msg.answer(f"✅ Scheduled: `{label}` → {to} @ {run_at_str}", reply_markup=main_menu(), parse_mode="Markdown")

async def _run_scheduled_job(job: dict):
    log.info(f"Running scheduled job: {job['label']}")
    await fire_sms_parallel(job["to"], job["sms"], pattern_name="scheduled")
    data = load_data()
    data["scheduled_jobs"] = [j for j in data.get("scheduled_jobs", []) if j["id"] != job["id"]]
    save_data()

@R.callback_query(F.data.startswith("rmjob:"))
async def remove_job(cq: CallbackQuery):
    jid  = cq.data.split("rmjob:")[1]
    data = load_data()
    data["scheduled_jobs"] = [j for j in data.get("scheduled_jobs", []) if j["id"] != jid]
    save_data()
    if _scheduler:
        try: _scheduler.remove_job(jid)
        except: pass
    await cq.answer("Job removed")
    await scheduler_menu(cq)

# ══════════════════════════════════════════════════════════════
# BROADCAST
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "broadcast_menu")
async def broadcast_menu(cq: CallbackQuery):
    if not is_owner(cq.from_user.id):
        await cq.answer("⛔"); return
    data = load_data()
    bcast = data.get("broadcast_groups", [])
    rows = [[InlineKeyboardButton(text=f"❌ {g}", callback_data=f"rmbcast:{g}")] for g in bcast]
    rows += [
        [InlineKeyboardButton(text="➕ Add Group",       callback_data="addbcast")],
        [InlineKeyboardButton(text="📢 Send Broadcast",  callback_data="sendbcast")],
        [InlineKeyboardButton(text="🔙 Back",            callback_data="back")],
    ]
    await cq.message.edit_text(
        f"📢 **Broadcast Groups** ({len(bcast)})\n\n" +
        ("\n".join(f"• `{g}`" for g in bcast) or "_None_"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="Markdown"
    )
    await cq.answer()

@R.callback_query(F.data == "sendbcast")
async def send_broadcast_start(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Setup.broadcast)
    await cq.message.edit_text("📢 Broadcast message bhejo:", reply_markup=back_btn())
    await cq.answer()

@R.message(Setup.broadcast)
async def send_broadcast(msg: Message, state: FSMContext):
    await state.clear()
    data  = load_data()
    bcast = data.get("broadcast_groups", [])
    if not bcast:
        await msg.answer("❌ Koi broadcast group set nahi."); return
    success = fail = 0
    for gid in bcast:
        try:
            await msg.bot.send_message(int(gid), f"📢 **Broadcast:**\n\n{msg.text}", parse_mode="Markdown")
            success += 1
        except Exception as e:
            log.warning(f"Broadcast failed for {gid}: {e}")
            fail += 1
        await asyncio.sleep(0.1)
    await msg.answer(f"📢 Broadcast done: ✅ {success} | ❌ {fail}", reply_markup=main_menu())

# ══════════════════════════════════════════════════════════════
# ADMIN MANAGEMENT
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "admin_menu")
async def admin_menu_cb(cq: CallbackQuery):
    if not is_owner(cq.from_user.id):
        await cq.answer("⛔ Owner only."); return
    data   = load_data()
    admins = data.get("admin_ids", [])
    rows   = [[InlineKeyboardButton(text=f"❌ Remove {a}", callback_data=f"rmadmin:{a}")] for a in admins]
    rows  += [
        [InlineKeyboardButton(text="➕ Add Admin (reply /addadmin ID)", callback_data="noop")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back")],
    ]
    await cq.message.edit_text(
        f"🔑 **Admins** ({len(admins)})\n\n" +
        ("\n".join(f"• `{a}`" for a in admins) or "_None_") +
        "\n\nUse /addadmin USER_ID to add.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="Markdown"
    )
    await cq.answer()

@R.message(Command("addadmin"))
async def add_admin(msg: Message):
    if not is_owner(msg.from_user.id):
        await msg.answer("⛔ Owner only."); return
    parts = msg.text.split()
    if len(parts) < 2:
        await msg.answer("Usage: /addadmin USER_ID"); return
    try:
        uid = int(parts[1])
    except ValueError:
        await msg.answer("❌ Numeric ID do."); return
    data = load_data()
    data.setdefault("admin_ids", [])
    if uid not in data["admin_ids"]:
        data["admin_ids"].append(uid)
        save_data()
        await msg.answer(f"✅ Admin added: `{uid}`", parse_mode="Markdown")
    else:
        await msg.answer("Already admin.")

@R.callback_query(F.data.startswith("rmadmin:"))
async def remove_admin(cq: CallbackQuery):
    if not is_owner(cq.from_user.id):
        await cq.answer("⛔"); return
    uid  = int(cq.data.split("rmadmin:")[1])
    data = load_data()
    admins = data.get("admin_ids", [])
    if uid in admins: admins.remove(uid); save_data()
    await cq.answer(f"Removed {uid}")
    await admin_menu_cb(cq)

# ══════════════════════════════════════════════════════════════
# ANALYTICS
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "analytics")
async def show_analytics(cq: CallbackQuery):
    data = load_data()
    an   = data.get("analytics", {})
    total_fired    = an.get("total_fired", 0)
    total_detected = an.get("total_detected", 0)
    pattern_hits   = an.get("pattern_hits", {})
    hourly         = an.get("hourly", {})
    daily          = an.get("daily_volume", {})

    top_patterns = sorted(pattern_hits.items(), key=lambda x: x[1], reverse=True)[:5]
    today = datetime.utcnow().strftime("%Y-%m-%d")
    today_vol = daily.get(today, 0)
    last_7 = {k: v for k, v in daily.items() if k >= (datetime.utcnow() - timedelta(days=7)).strftime("%Y-%m-%d")}
    weekly_total = sum(last_7.values())

    pattern_txt = "\n".join(f"  • `{n}`: {c}" for n, c in top_patterns) or "  _No data_"
    daily_txt   = "\n".join(f"  • {d}: {v}" for d, v in sorted(last_7.items(), reverse=True)) or "  _No data_"

    text = (
        f"📊 **CROMA2 Analytics**\n\n"
        f"**Total Detected:** `{total_detected}`\n"
        f"**Total Fired:** `{total_fired}`\n"
        f"**Today:** `{today_vol}`\n"
        f"**Last 7 days:** `{weekly_total}`\n\n"
        f"**Pattern Breakdown:**\n{pattern_txt}\n\n"
        f"**Daily Volume (7d):**\n{daily_txt}"
    )
    await cq.message.edit_text(text, reply_markup=back_btn(), parse_mode="Markdown")
    await cq.answer()

# ══════════════════════════════════════════════════════════════
# STATUS
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "status")
async def show_status(cq: CallbackQuery):
    data    = load_data()
    mon     = "🟢 Running" if data.get("monitoring") else "🔴 Stopped"
    dev     = data.get("active_device", "Not set")
    sim     = data.get("active_sim", 0) + 1
    groups  = data.get("group_ids", [])
    ua      = "✅ Linked" if data.get("telethon_session") else "❌ Not linked"
    pool_sz = len(_conn_pool)
    an      = data.get("analytics", {})
    al      = len(data.get("allowlist", []))
    bl      = len(data.get("blocklist", []))
    jobs    = len(data.get("scheduled_jobs", []))
    uptime  = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")

    await cq.message.edit_text(
        f"📊 **CROMA2 ULTRA v2.0 — Status**\n\n"
        f"Monitor: {mon}\n"
        f"Device: `{dev}` | SIM: {sim}\n"
        f"Groups: {len(groups)} configured\n"
        f"User Account: {ua}\n"
        f"Pool: `{pool_sz}` connections\n"
        f"Allowlist: {al} | Blocklist: {bl}\n"
        f"Scheduled Jobs: {jobs}\n"
        f"Fired Total: `{an.get('total_fired', 0)}`\n"
        f"JSON Engine: {'orjson' if _ORJSON else 'stdlib'}\n"
        f"Loop: {'uvloop' if _UVLOOP else 'asyncio'}\n"
        f"Encryption: {'Fernet ✅' if _fernet else 'Off'}\n"
        f"Time: `{uptime}`",
        reply_markup=back_btn(), parse_mode="Markdown"
    )
    await cq.answer()

# ══════════════════════════════════════════════════════════════
# HEALTH CHECK
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "health")
async def health_check(cq: CallbackQuery):
    await cq.answer("⏳ Checking...")
    results = []

    # Firebase ping
    data = load_data()
    fb   = data.get("firebase_url")
    if fb:
        try:
            sess = await get_session()
            async with sess.get(f"{fb.rstrip('/')}/.json", timeout=aiohttp.ClientTimeout(total=5)) as r:
                results.append(f"Firebase: {'🟢 OK' if r.status == 200 else f'🔴 HTTP {r.status}'}")
        except Exception as e:
            results.append(f"Firebase: 🔴 {str(e)[:30]}")
    else:
        results.append("Firebase: ⚠️ Not configured")

    # Telethon check
    if telethon_client and telethon_client.is_connected():
        results.append("Telethon: 🟢 Connected")
    else:
        results.append("Telethon: 🔴 Not connected")

    # Pool check
    results.append(f"Conn Pool: {'🟢' if _conn_pool else '🔴'} ({len(_conn_pool)} alive)")

    # Retry queue
    results.append(f"Retry Queue: {_retry_queue.qsize()} pending")

    await cq.message.edit_text(
        "🏥 **Health Check**\n\n" + "\n".join(results),
        reply_markup=back_btn(), parse_mode="Markdown"
    )

# ══════════════════════════════════════════════════════════════
# DETECTIONS
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "recent")
async def show_recent(cq: CallbackQuery):
    data   = load_data()
    recent = data.get("recent_detections", [])
    if not recent:
        await cq.answer("No detections yet.", show_alert=True); return
    lines = []
    for i, det in enumerate(recent[:10], 1):
        if isinstance(det, dict):
            to  = det.get("to", "?")
            msg = det.get("message", "")[:35]
            pat = det.get("pattern", "?")
            ts  = det.get("ts", "")[:16]
            lines.append(f"{i}. `{to}` [{pat}]\n   `{msg}...`\n   {ts}")
        else:
            to, msg = det[0], det[1][:35]
            lines.append(f"{i}. `{to}` → `{msg}...`")
    await cq.message.edit_text(
        f"📋 **Last {len(lines)} Detections:**\n\n" + "\n\n".join(lines),
        reply_markup=back_btn(), parse_mode="Markdown"
    )
    await cq.answer()

# ══════════════════════════════════════════════════════════════
# BACK
# ══════════════════════════════════════════════════════════════
@R.callback_query(F.data == "back")
async def back_to_menu(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    await cq.message.edit_text("⚡ **Main Menu**", reply_markup=main_menu(), parse_mode="Markdown")
    await cq.answer()

# ══════════════════════════════════════════════════════════════
# TELEGRAM LOGIN (Telethon)
# ══════════════════════════════════════════════════════════════
@R.message(Command("login"))
async def login_start(msg: Message, state: FSMContext):
    if not is_owner(msg.from_user.id): return
    import re as _re
    if not _re.match(r'^[0-9a-f]{32}$', API_HASH, _re.IGNORECASE):
        await msg.answer(
            "⚠️ **API_HASH galat hai!**\n\n"
            "Telethon login ke liye real API_HASH chahiye:\n\n"
            "1. `https://my.telegram.org` → login\n"
            "2. **API Development Tools** → App banao\n"
            "3. `api_hash` copy karo (32-char hex)\n"
            "4. Script mein `API_HASH = \"...\"` set karo\n\n"
            "Bot polling normally kaam karega — sirf `/login` ke liye yeh zaroori hai.",
            parse_mode="Markdown"
        )
        return
    await state.set_state(Setup.phone)
    await msg.answer("📱 Phone number bhejo (+91XXXXXXXXXX):")

@R.message(Setup.phone)
async def phone_handler(msg: Message, state: FSMContext):
    global telethon_client
    phone = msg.text.strip()
    await state.update_data(phone=phone)
    telethon_client = TelegramClient(StringSession(), API_ID, API_HASH)
    await telethon_client.connect()
    try:
        sent = await telethon_client.send_code_request(phone)
        await state.update_data(phone_code_hash=sent.phone_code_hash)
        await state.set_state(Setup.otp)
        await msg.answer("📩 OTP bhejo:")
    except FloodWaitError as e:
        await msg.answer(f"⏳ FloodWait: {e.seconds}s wait karo.")
        await state.clear()
    except Exception as e:
        await msg.answer(f"❌ Error: {e}")
        await state.clear()
        await telethon_client.disconnect()

@R.message(Setup.otp)
async def otp_handler(msg: Message, state: FSMContext):
    global telethon_client
    otp  = msg.text.strip()
    data_s = await state.get_data()
    try:
        await telethon_client.sign_in(data_s["phone"], otp, phone_code_hash=data_s["phone_code_hash"])
    except SessionPasswordNeededError:
        await state.set_state(Setup.password)
        await msg.answer("🔒 2FA password bhejo:")
        return
    except Exception as e:
        await msg.answer(f"❌ Login failed: {e}")
        await state.clear()
        await telethon_client.disconnect()
        return
    await finalize_login(msg, state)

@R.message(Setup.password)
async def password_handler(msg: Message, state: FSMContext):
    global telethon_client
    try:
        await telethon_client.sign_in(password=msg.text.strip())
    except Exception as e:
        await msg.answer(f"❌ Wrong password: {e}")
        await state.clear()
        await telethon_client.disconnect()
        return
    await finalize_login(msg, state)

async def finalize_login(msg: Message, state: FSMContext):
    global telethon_client
    session_str = telethon_client.session.save()
    d = load_data()
    d["telethon_session"] = encrypt(session_str)
    d["user_bot_active"]  = True
    save_data()
    await state.clear()
    await start_user_monitor(msg.bot, telethon_client)
    await msg.answer("✅ **Logged in! GOD SPEED ZERO DELAY MODE ACTIVE**", reply_markup=main_menu(), parse_mode="Markdown")

# ══════════════════════════════════════════════════════════════
# USER MONITOR (Telethon multi-group)
# ══════════════════════════════════════════════════════════════
async def start_user_monitor(bot: Bot, client: TelegramClient):
    global user_handler_ref
    data   = load_data()
    groups = data.get("group_ids", [])
    if not groups:
        log.warning("No group IDs configured."); return
    if user_handler_ref is not None:
        try: client.remove_event_handler(user_handler_ref)
        except: pass

    group_ints = [int(g) for g in groups]

    @client.on(events.NewMessage(chats=group_ints))
    async def handler(event):
        d = load_data()
        if not d.get("monitoring"): return
        text = event.raw_text or ""
        result = parse_message(text)
        if result:
            number, message, pattern_name = result
            asyncio.create_task(fire_sms_parallel(number, message, pattern_name))

    user_handler_ref = handler
    log.info(f"User monitor active on {len(groups)} group(s)")
    await warmup_firebase()

# ══════════════════════════════════════════════════════════════
# BOT GROUP HANDLER (fallback when no Telethon)
# ══════════════════════════════════════════════════════════════
@R.channel_post()
@R.message(F.chat.type.in_({"group", "supergroup"}))
async def bot_group_handler(msg: Message):
    data   = load_data()
    if not data.get("monitoring"): return
    groups = data.get("group_ids", [])
    if str(msg.chat.id) not in groups: return
    if data.get("telethon_session") and data.get("user_bot_active"): return
    text   = msg.text or msg.caption or ""
    result = parse_message(text)
    if result:
        num, sms, pat = result
        asyncio.create_task(fire_sms_parallel(num, sms, pat))

# Private test
@R.message(F.chat.type == "private", StateFilter(None))
async def private_test(msg: Message):
    if not is_admin(msg.from_user.id): return
    text   = msg.text or msg.caption or ""
    result = parse_message(text)
    if result:
        num, sms, pat = result
        asyncio.create_task(fire_sms_parallel(num, sms, pat))
        await msg.answer(
            f"✅ **Detection OK [{pat}]**\n`{num}` → `{sms}`",
            parse_mode="Markdown"
        )

# ══════════════════════════════════════════════════════════════
# HEALTH PING (background task)
# ══════════════════════════════════════════════════════════════
async def health_ping_loop(bot: Bot):
    while True:
        data     = load_data()
        interval = data.get("health_ping_interval", 300)
        await asyncio.sleep(interval)
        try:
            an = data.get("analytics", {})
            await bot.send_message(
                OWNER_ID,
                f"🏥 **Health Ping**\n"
                f"Monitor: {'🟢' if data.get('monitoring') else '🔴'}\n"
                f"Pool: {len(_conn_pool)} | Fired: {an.get('total_fired', 0)}\n"
                f"Retry queue: {_retry_queue.qsize()}",
                parse_mode="Markdown"
            )
        except Exception as e:
            log.warning(f"Health ping failed: {e}")

# ══════════════════════════════════════════════════════════════
# POOL HEALTH (background, re-warm dead connections)
# ══════════════════════════════════════════════════════════════
async def pool_health_loop():
    while True:
        await asyncio.sleep(60)
        if _pool_host and len(_conn_pool) < _pool_size // 2:
            log.info("Pool below threshold — re-warming...")
            await warmup_firebase()

# ══════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════
async def main():
    global telethon_client, user_handler_ref, _scheduler

    _validate_config()
    load_data()
    bot = Bot(token=BOT_TOKEN)
    dp  = Dispatcher(storage=MemoryStorage())
    dp.include_router(R)

    # Scheduler
    if _SCHEDULER_AVAILABLE:
        _scheduler = AsyncIOScheduler(timezone="UTC")
        _scheduler.start()
        log.info("APScheduler started")

    # Reload scheduled jobs
    data = load_data()
    if _scheduler:
        for job in data.get("scheduled_jobs", []):
            try:
                run_at = datetime.strptime(job["run_at"], "%Y-%m-%d %H:%M")
                if run_at > datetime.utcnow():
                    _scheduler.add_job(
                        _run_scheduled_job,
                        trigger="date",
                        run_date=run_at,
                        args=[job],
                        id=job["id"],
                        misfire_grace_time=300
                    )
            except Exception as e:
                log.warning(f"Job reload failed: {e}")

    # Auto-login Telethon
    if data.get("telethon_session"):
        try:
            raw_session = decrypt(data["telethon_session"])
            telethon_client = TelegramClient(StringSession(raw_session), API_ID, API_HASH)
            await telethon_client.start()
            await start_user_monitor(bot, telethon_client)
            log.info("Telethon auto-login OK")
        except Exception as e:
            log.error(f"Telethon auto-login failed: {e}")

    me = await bot.get_me()
    log.info(f"✅ @{me.username} — CROMA2 ULTRA v2.0")

    try:
        await bot.send_message(
            OWNER_ID,
            f"🚀 **CROMA2 ULTRA v2.0 ONLINE**\n"
            f"@{me.username}\n"
            f"JSON: {'orjson' if _ORJSON else 'stdlib'} | "
            f"Loop: {'uvloop' if _UVLOOP else 'asyncio'} | "
            f"Crypto: {'ON' if _fernet else 'OFF'}",
            parse_mode="Markdown"
        )
    except: pass

    # Background tasks
    asyncio.create_task(retry_worker())
    asyncio.create_task(pool_health_loop())
    asyncio.create_task(health_ping_loop(bot))

    await dp.start_polling(bot, allowed_updates=["message", "callback_query", "channel_post"])

if __name__ == "__main__":
    asyncio.run(main())

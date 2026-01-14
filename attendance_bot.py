# attendance_bot.py
# Telegram Attendance Bot (SQLite) — name selection + daily submissions + date-based summary
#
# Enhancements:
# 1) Submissions are grouped by STATUS in the daily summary.
# 2) "Others" requires free-text input (tap Others -> type reason -> stored).
#
# Install:
#   pip install python-telegram-bot==21.6
#
# Token handling:
# - Create a local ".env" file in the same folder:
#     TELEGRAM_BOT_TOKEN=your_token_here
#     ATTENDANCE_ADMIN_IDS=123456789,987654321
#
# Run:
#   python attendance_bot.py

import os

# ===== Simple .env loader (must be before BOT_TOKEN is read) =====
def load_dotenv(path: str = ".env") -> None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip()
                if key:
                    os.environ[key] = value
    except FileNotFoundError:
        pass

load_dotenv()
# ================================================================

import sqlite3
import secrets
import string
from datetime import datetime, timedelta, timezone, date

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================
# CONFIG
# =========================
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

ADMIN_IDS_RAW = os.getenv("ATTENDANCE_ADMIN_IDS", "").strip()
ADMIN_IDS = set()
if ADMIN_IDS_RAW:
    for x in ADMIN_IDS_RAW.split(","):
        x = x.strip()
        if x.isdigit():
            ADMIN_IDS.add(int(x))

DB_PATH = "attendance.db"

# Singapore timezone (UTC+8) without external libs
SG_TZ = timezone(timedelta(hours=8))

# Attendance refresh cutoff (23:59 Singapore time)
CUTOFF_HOUR = 23
CUTOFF_MINUTE = 59

# Attendance status options (key, label)
STATUSES = [
    ("PRESENT", "Present"),
    ("LATE", "Will be late / On the way"),
    ("LOCAL_LEAVE", "Local Leave"),
    ("CHILDCARE", "Childcare Leave"),
    ("MC", "Medical Leave"),
    ("OTHERS", "Others"),
]
STATUS_LABEL = {k: v for k, v in STATUSES}
STATUS_ORDER = [k for k, _ in STATUSES]

# =========================
# NOMINAL ROLL (EDIT THIS)
# =========================
# Format: "RANK Full Name"
NOMINAL_ROLL = [
    "MAJ Low Yong Kee",
    "LCDR Cepy Cahyawan",
    "LTC Sung Wei Pei",
    "ME5 Desmond Toh",
    "MAJ Jon Teo",
    "MAJ Tan Kun Sheng",
    "MAJ Lim Yi Ling",
    "MAJ Andy Lee",
    "MAJ Mohd Aliff",
    "ME5 S Subash",
    "MAJ Tay Weng Yew",
    "MAJ Sonal Chauhan",
    "MAJ Koh Jia Hao",
    "MAJ Jake Zhang",
]

# =========================
# Time/date helpers
# =========================
def attendance_date_sg() -> date:
    """
    Returns the 'attendance date' based on a daily refresh cutoff.
    If current SG time is >= 23:59, we consider it the NEXT day's attendance.
    """
    now = datetime.now(SG_TZ)
    cutoff = now.replace(hour=CUTOFF_HOUR, minute=CUTOFF_MINUTE, second=0, microsecond=0)
    if now >= cutoff:
        return (now + timedelta(days=1)).date()
    return now.date()

def fmt_header_ddmmyy(d: date) -> str:
    # Header requested as DDMMYY (no slashes)
    return d.strftime("%d%m%y")

def fmt_ddmmyy_hhmm(iso_ts: str) -> str:
    """
    Convert ISO timestamp (SG) to 'DD/MM/YY HH:MM'
    """
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.strftime("%d/%m/%y %H:%M")
    except Exception:
        return iso_ts

# =========================
# DB
# =========================
def db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn

def now_iso_sg() -> str:
    return datetime.now(SG_TZ).isoformat(timespec="seconds")

def generate_person_code(conn: sqlite3.Connection, length: int = 6) -> str:
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(length))
        try:
            # probe uniqueness
            conn.execute("INSERT INTO persons (display_name, code) VALUES (?, ?)", ("__probe__", code))
            conn.execute("DELETE FROM persons WHERE display_name='__probe__' AND code=?", (code,))
            conn.commit()
            return code
        except sqlite3.IntegrityError:
            continue

def ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str):
    """
    Add column if missing. ddl example: "note TEXT"
    """
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table})")
    cols = {row[1] for row in cur.fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
        conn.commit()

def init_db():
    conn = db_conn()
    cur = conn.cursor()

    # Persons = nominal roll entries
    cur.execute("""
        CREATE TABLE IF NOT EXISTS persons (
            person_id INTEGER PRIMARY KEY AUTOINCREMENT,
            display_name TEXT UNIQUE NOT NULL,
            code TEXT UNIQUE NOT NULL
        )
    """)

    # Telegram user to selected person
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_binding (
            telegram_user_id INTEGER PRIMARY KEY,
            person_id INTEGER UNIQUE NOT NULL,
            bound_at TEXT NOT NULL,
            FOREIGN KEY (person_id) REFERENCES persons(person_id) ON DELETE CASCADE
        )
    """)

    # Daily attendance records
    cur.execute("""
        CREATE TABLE IF NOT EXISTS attendance_daily (
            attend_date TEXT NOT NULL,
            person_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            note TEXT,  -- optional (used for OTHERS)
            submitted_by_telegram_user_id INTEGER NOT NULL,
            submitted_at TEXT NOT NULL,
            PRIMARY KEY (attend_date, person_id),
            FOREIGN KEY (person_id) REFERENCES persons(person_id) ON DELETE CASCADE
        )
    """)
    conn.commit()

    # Migration safety: ensure note exists even if DB created previously without it
    ensure_column(conn, "attendance_daily", "note", "note TEXT")

    # Seed nominal roll
    for name in NOMINAL_ROLL:
        name = name.strip()
        if not name:
            continue
        try:
            code = generate_person_code(conn, length=6)
            conn.execute("INSERT INTO persons (display_name, code) VALUES (?, ?)", (name, code))
            conn.commit()
        except sqlite3.IntegrityError:
            pass

    conn.close()

# =========================
# DB Operations
# =========================
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def get_person_by_display_name(display_name: str):
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("SELECT person_id, display_name, code FROM persons WHERE display_name = ?", (display_name,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {"person_id": row[0], "display_name": row[1], "code": row[2]}

def get_binding(telegram_user_id: int):
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT b.telegram_user_id, b.person_id, b.bound_at, p.display_name, p.code
        FROM user_binding b
        JOIN persons p ON p.person_id = b.person_id
        WHERE b.telegram_user_id = ?
    """, (telegram_user_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "telegram_user_id": row[0],
        "person_id": row[1],
        "bound_at": row[2],
        "display_name": row[3],
        "code": row[4],
    }

def bind_user_to_person(telegram_user_id: int, person_id: int) -> tuple[bool, str]:
    conn = db_conn()
    try:
        cur = conn.cursor()

        cur.execute("SELECT person_id FROM user_binding WHERE telegram_user_id = ?", (telegram_user_id,))
        if cur.fetchone():
            return False, "You are already linked to a name. If this is wrong, ask the admin to reset your binding."

        cur.execute("SELECT telegram_user_id FROM user_binding WHERE person_id = ?", (person_id,))
        if cur.fetchone():
            return False, "That name is already taken by another Telegram account. If this is a mistake, ask the admin."

        conn.execute(
            "INSERT INTO user_binding (telegram_user_id, person_id, bound_at) VALUES (?, ?, ?)",
            (telegram_user_id, person_id, now_iso_sg()),
        )
        conn.commit()
        return True, "Linked successfully."
    finally:
        conn.close()

def upsert_daily_attendance(attend_date: str, person_id: int, status: str, submitted_by: int, note: str | None = None):
    conn = db_conn()
    conn.execute("""
        INSERT INTO attendance_daily (attend_date, person_id, status, note, submitted_by_telegram_user_id, submitted_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(attend_date, person_id) DO UPDATE SET
            status=excluded.status,
            note=excluded.note,
            submitted_by_telegram_user_id=excluded.submitted_by_telegram_user_id,
            submitted_at=excluded.submitted_at
    """, (attend_date, person_id, status, note, submitted_by, now_iso_sg()))
    conn.commit()
    conn.close()

def fetch_daily_summary(attend_date: str):
    """
    Returns:
    - total_persons
    - counts dict by status
    - detailed rows: (display_name, code, status, note, submitted_at)
    - no_response list: (display_name, code)
    """
    conn = db_conn()
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM persons")
    total = cur.fetchone()[0]

    cur.execute("""
        SELECT p.display_name, p.code, a.status, a.note, a.submitted_at
        FROM attendance_daily a
        JOIN persons p ON p.person_id = a.person_id
        WHERE a.attend_date = ?
        ORDER BY p.display_name COLLATE NOCASE
    """, (attend_date,))
    rows = cur.fetchall()

    counts = {k: 0 for k in STATUS_ORDER}
    for _, _, st, _note, _ts in rows:
        if st in counts:
            counts[st] += 1

    cur.execute("""
        SELECT p.display_name, p.code
        FROM persons p
        LEFT JOIN attendance_daily a
            ON a.person_id = p.person_id AND a.attend_date = ?
        WHERE a.person_id IS NULL
        ORDER BY p.display_name COLLATE NOCASE
    """, (attend_date,))
    no_resp = cur.fetchall()

    conn.close()
    return total, counts, rows, no_resp

def reset_day(attend_date: str):
    conn = db_conn()
    conn.execute("DELETE FROM attendance_daily WHERE attend_date = ?", (attend_date,))
    conn.commit()
    conn.close()

def admin_reset_binding(telegram_user_id: int):
    conn = db_conn()
    conn.execute("DELETE FROM user_binding WHERE telegram_user_id = ?", (telegram_user_id,))
    conn.commit()
    conn.close()

# =========================
# UI Builders
# =========================
def status_keyboard():
    buttons = []
    for k, label in STATUSES:
        buttons.append([InlineKeyboardButton(label, callback_data=f"STATUS:{k}")])
    buttons.append([InlineKeyboardButton("View today's summary", callback_data="SUMMARY:TODAY")])
    return InlineKeyboardMarkup(buttons)

def name_keyboard(page: int = 0, page_size: int = 7):
    total = len(NOMINAL_ROLL)
    start = page * page_size
    end = min(start + page_size, total)
    chunk = NOMINAL_ROLL[start:end]

    buttons = [[InlineKeyboardButton(n, callback_data=f"NAME:{n}")] for n in chunk]

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅ Prev", callback_data=f"NAMEPAGE:{page-1}"))
    if end < total:
        nav.append(InlineKeyboardButton("Next ➡", callback_data=f"NAMEPAGE:{page+1}"))
    if nav:
        buttons.append(nav)

    return InlineKeyboardMarkup(buttons)

def format_counts(total: int, counts: dict) -> str:
    lines = []
    for k in STATUS_ORDER:
        lines.append(f"{counts.get(k,0)}/{total} {STATUS_LABEL[k]}")
    responded = sum(counts.get(k, 0) for k in STATUS_ORDER)
    lines.append(f"{total - responded}/{total} No response yet")
    return "\n".join(lines)

def format_daily_summary_text(attend_date: str) -> str:
    total, counts, rows, no_resp = fetch_daily_summary(attend_date)

    d_obj = date.fromisoformat(attend_date)
    header = f"Attendance Summary — {fmt_header_ddmmyy(d_obj)} (SG)\n\n"
    summary = format_counts(total, counts)

    # Group submissions by status
    grouped: dict[str, list[tuple[str, str | None, str]]] = {k: [] for k in STATUS_ORDER}
    # tuple: (display_name, note, submitted_at)
    for display_name, _code, st, note, submitted_at in rows:
        if st not in grouped:
            grouped[st] = []
        grouped[st].append((display_name, note, submitted_at))

    submissions_lines: list[str] = []
    submissions_lines.append("\n\nSubmissions (grouped):")
    any_sub = any(len(grouped.get(k, [])) > 0 for k in STATUS_ORDER)

    if not any_sub:
        submissions_lines.append("- (No submissions yet)")
    else:
        for st in STATUS_ORDER:
            entries = grouped.get(st, [])
            if not entries:
                continue
            submissions_lines.append(f"\n{STATUS_LABEL.get(st, st)}:")
            for display_name, note, submitted_at in entries:
                ts = fmt_ddmmyy_hhmm(submitted_at)
                if st == "OTHERS":
                    clean_note = (note or "").strip()
                    if clean_note:
                        submissions_lines.append(f"- {display_name} – {STATUS_LABEL[st]} ({clean_note}) – {ts}")
                    else:
                        submissions_lines.append(f"- {display_name} – {STATUS_LABEL[st]} – {ts}")
                else:
                    submissions_lines.append(f"- {display_name} – {STATUS_LABEL[st]} – {ts}")

    noresp_lines = []
    noresp_lines.append("\n\nNo response:")
    if no_resp:
        for display_name, _code in no_resp:
            noresp_lines.append(f"- {display_name}")
    else:
        noresp_lines.append("- (Everyone has responded)")

    return header + summary + "\n" + "\n".join(submissions_lines) + "\n" + "\n".join(noresp_lines)

# =========================
# Handlers
# =========================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    uid = update.effective_user.id
    binding = get_binding(uid)

    if binding:
        await update.message.reply_text(
            f"Linked as: {binding['display_name']} ({binding['code']})\n\n"
            "Select your attendance status:",
            reply_markup=status_keyboard(),
        )
        return

    await update.message.reply_text(
        "Welcome. Please select your name (this is one-time binding to your Telegram account):",
        reply_markup=name_keyboard(page=0),
    )

async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    uid = update.effective_user.id
    binding = get_binding(uid)
    if binding:
        await update.message.reply_text(
            f"Telegram ID: {uid}\n"
            f"Linked as: {binding['display_name']} ({binding['code']})"
        )
    else:
        await update.message.reply_text(
            f"Telegram ID: {uid}\nNot linked yet. Use /start to select your name."
        )

async def mark(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return

    uid = update.effective_user.id
    binding = get_binding(uid)
    if not binding:
        await update.message.reply_text(
            "You are not linked to a name yet. Use /start and select your name first."
        )
        return

    await update.message.reply_text(
        f"Linked as: {binding['display_name']} ({binding['code']})\n\n"
        "Select your attendance status:",
        reply_markup=status_keyboard(),
    )

async def summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    attend_date = str(attendance_date_sg())
    await update.message.reply_text(format_daily_summary_text(attend_date))

async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("Not authorized.")
        return
    attend_date = str(attendance_date_sg())
    await update.message.reply_text(format_daily_summary_text(attend_date))

async def reset_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.effective_user:
        return
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("Not authorized.")
        return
    attend_date = str(attendance_date_sg())
    reset_day(attend_date)
    await update.message.reply_text(f"Reset done for {fmt_header_ddmmyy(date.fromisoformat(attend_date))} (SG).")

async def reset_binding_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Admin usage:
      /resetbinding <telegram_user_id>
    """
    if not update.message or not update.effective_user:
        return
    uid = update.effective_user.id
    if not is_admin(uid):
        await update.message.reply_text("Not authorized.")
        return

    parts = (update.message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await update.message.reply_text("Usage: /resetbinding <telegram_user_id>")
        return

    target_id = int(parts[1])
    admin_reset_binding(target_id)
    await update.message.reply_text(f"Binding reset for Telegram ID: {target_id}")

async def free_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Captures free-text for OTHERS reason after user taps Others.
    """
    if not update.message or not update.effective_user:
        return

    uid = update.effective_user.id
    waiting = context.user_data.get("awaiting_others", False)
    if not waiting:
        return  # ignore normal chat; bot is button-driven

    binding = get_binding(uid)
    if not binding:
        context.user_data.pop("awaiting_others", None)
        await update.message.reply_text("You are not linked yet. Use /start to select your name.")
        return

    reason = (update.message.text or "").strip()
    if not reason:
        await update.message.reply_text("Please type a short reason for 'Others'.")
        return

    # keep it reasonable
    if len(reason) > 120:
        reason = reason[:120].rstrip() + "..."

    attend_date = str(attendance_date_sg())
    upsert_daily_attendance(
        attend_date=attend_date,
        person_id=binding["person_id"],
        status="OTHERS",
        submitted_by=uid,
        note=reason,
    )

    context.user_data.pop("awaiting_others", None)

    total, counts, _, _ = fetch_daily_summary(attend_date)
    confirm = (
        f"Recorded for {fmt_header_ddmmyy(date.fromisoformat(attend_date))} (SG):\n"
        f"{binding['display_name']}\n"
        f"Status: {STATUS_LABEL['OTHERS']}\n"
        f"Reason: {reason}\n\n"
        "Overall (today):\n"
        + format_counts(total, counts)
    )
    await update.message.reply_text(confirm, reply_markup=status_keyboard())

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.from_user:
        return

    await query.answer()
    uid = query.from_user.id
    data = query.data or ""

    # Name selection paging
    if data.startswith("NAMEPAGE:"):
        try:
            page = int(data.split(":", 1)[1])
        except ValueError:
            page = 0
        await query.edit_message_text(
            "Please select your name (one-time binding):",
            reply_markup=name_keyboard(page=page),
        )
        return

    # Name selection
    if data.startswith("NAME:"):
        selected = data.split(":", 1)[1].strip()
        person = get_person_by_display_name(selected)
        if not person:
            await query.edit_message_text("That name is not available. Please try again with /start.")
            return

        ok, msg = bind_user_to_person(uid, person["person_id"])
        if not ok:
            await query.edit_message_text(msg)
            return

        await query.edit_message_text(
            f"{msg}\n\nLinked as: {person['display_name']} ({person['code']})\n\n"
            "Now select your attendance status:",
            reply_markup=status_keyboard(),
        )
        return

    # Summary view
    if data == "SUMMARY:TODAY":
        attend_date = str(attendance_date_sg())
        text = format_daily_summary_text(attend_date)
        await query.edit_message_text(text, reply_markup=status_keyboard())
        return

    # Status submission
    if data.startswith("STATUS:"):
        status_key = data.split(":", 1)[1].strip()
        if status_key not in STATUS_LABEL:
            await query.edit_message_text("Invalid status. Please try again.")
            return

        binding = get_binding(uid)
        if not binding:
            await query.edit_message_text("You are not linked to a name yet. Use /start and select your name first.")
            return

        attend_date = str(attendance_date_sg())

        # If OTHERS, ask for free text instead of recording immediately
        if status_key == "OTHERS":
            context.user_data["awaiting_others"] = True
            await query.edit_message_text(
                "Please type your reason for 'Others' (max 120 chars).",
            )
            return

        # Normal statuses: record immediately (note cleared)
        upsert_daily_attendance(
            attend_date=attend_date,
            person_id=binding["person_id"],
            status=status_key,
            submitted_by=uid,
            note=None,
        )

        total, counts, _, _ = fetch_daily_summary(attend_date)
        confirm = (
            f"Recorded for {fmt_header_ddmmyy(date.fromisoformat(attend_date))} (SG):\n"
            f"{binding['display_name']}\n"
            f"Status: {STATUS_LABEL[status_key]}\n\n"
            "Overall (today):\n"
            + format_counts(total, counts)
        )
        await query.edit_message_text(confirm, reply_markup=status_keyboard())
        return

    await query.edit_message_text("Unknown action. Use /start.")

# =========================
# Main
# =========================
def main():
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("mark", mark))
    app.add_handler(CommandHandler("summary", summary))
    app.add_handler(CommandHandler("report", report))               # admin-only
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler("reset_today", reset_today))     # admin-only
    app.add_handler(CommandHandler("resetbinding", reset_binding_cmd))  # admin-only

    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text_handler))

    app.run_polling(close_loop=False)

if __name__ == "__main__":
    main()
           
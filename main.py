"""
Telegram Bot: BP & Weight Tracker for Асилбек

Features
- Private access: new users must be approved by admin first.
- Add measurements by sending messages like "130/85 102" or "120-80" or "вес 102.5".
- Timestamps are captured automatically (Asia/Tashkent).
- Quick views: last 5 days summary.
- Charts: last 5 days, 7 days (week), 30 days (month), 365 days (year).
- CSV export for a chosen period.
- Simple recommendations after each entry based on recent values.

How to run
1) Python 3.11+
2) pip install -r requirements.txt (list below)
3) set environment variables:
   - BOT_TOKEN=123456:ABC...
   - ADMIN_ID=123456789   # ваш Telegram user id
4) python main.py

requirements.txt
-----------------
python-telegram-bot==20.7
SQLAlchemy==2.0.32
pytz==2024.1
matplotlib==3.9.0
pandas==2.2.2

(опционально) Для Windows, если будут проблемы со сборкой matplotlib, установите через
pip install --only-binary=:all: matplotlib

"""
import os
import io
import re
import csv
import math
import pytz
import logging
from datetime import datetime, timedelta
from typing import Optional, Tuple, List

import matplotlib
matplotlib.use("Agg")  # Headless backend for servers
import matplotlib.pyplot as plt

from sqlalchemy import create_engine, Column, Integer, Float, DateTime, String, Boolean, ForeignKey, select, func
from sqlalchemy.orm import declarative_base, Session, relationship

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes

# ===================== Config =====================
from dotenv import load_dotenv
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
TZ = pytz.timezone("Asia/Tashkent")  # фиксируем часовой пояс

if not BOT_TOKEN:
    raise SystemExit("Please set BOT_TOKEN env var.")
if not ADMIN_ID:
    raise SystemExit("Please set ADMIN_ID env var (your Telegram numeric ID).")

# ===================== Logging =====================
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

# ===================== DB Models =====================
Base = declarative_base()
from sqlalchemy.engine.url import make_url

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL:
    # normalize postgres URL for SQLAlchemy
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg2://", 1)
    engine = create_engine(DATABASE_URL, echo=False, future=True, pool_pre_ping=True)
else:
    engine = create_engine("sqlite:///bot.db", echo=False, future=True)

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    tg_id = Column(Integer, unique=True, index=True, nullable=False)
    username = Column(String, nullable=True)
    first_name = Column(String, nullable=True)
    approved = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(tz=TZ))

    measurements = relationship("Measurement", back_populates="user")

class Measurement(Base):
    __tablename__ = "measurements"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    systolic = Column(Integer, nullable=True)   # САД
    diastolic = Column(Integer, nullable=True)  # ДАД
    weight = Column(Float, nullable=True)       # кг
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(tz=TZ), index=True)

    user = relationship("User", back_populates="measurements")

Base.metadata.create_all(engine)

# ===================== Helpers =====================
BP_REGEX = re.compile(r"^\s*(\d{2,3})\s*[\\/\\-]\s*(\d{2,3})(?:\D+(\d{2,3}(?:[\.,]\d+)?))?\s*$")
WEIGHT_REGEX = re.compile(r"(?i)^(?:вес|weight|wt)\s*[:=\-]?\s*(\d{2,3}(?:[\.,]\d+)?)\s*$")
ONLY_BPNUM = re.compile(r"^\s*(\d{2,3})\s*[\\/\\-]\s*(\d{2,3})\s*$")
ONLY_WTNUM = re.compile(r"^\s*(\d{2,3}(?:[\.,]\d+)?)\s*$")

async def get_or_create_user(update: Update) -> User:
    tg = update.effective_user
    with Session(engine) as s:
        u = s.scalar(select(User).where(User.tg_id == tg.id))
        if not u:
            u = User(tg_id=tg.id, username=tg.username, first_name=tg.first_name, approved=(tg.id == ADMIN_ID))
            s.add(u)
            s.commit()
            s.refresh(u)
        return u

async def ensure_approved(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[User]:
    u = await get_or_create_user(update)
    if not u.approved:
        # send approval request to admin
        await notify_admin_request(u, context)
        await update.effective_message.reply_text(
            "Ваш запрос на доступ отправлен администратору. Пожалуйста, дождитесь одобрения."
        )
        return None
    return u

async def notify_admin_request(u: User, context: ContextTypes.DEFAULT_TYPE):
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Одобрить", callback_data=f"approve:{u.tg_id}"),
            InlineKeyboardButton("🚫 Отклонить", callback_data=f"reject:{u.tg_id}"),
        ]
    ])
    try:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(f"Запрос на доступ:\n\n"
                  f"ID: {u.tg_id}\n"
                  f"Username: @{u.username if u.username else '-'}\n"
                  f"Имя: {u.first_name or '-'}"),
            reply_markup=kb,
        )
    except Exception as e:
        logger.warning(f"Failed to notify admin: {e}")

# --------------------- Charts ----------------------

def fetch_measurements(s: Session, user_id: int, days: int) -> List[Measurement]:
    since = datetime.now(tz=TZ) - timedelta(days=days)
    return s.scalars(
        select(Measurement)
        .where(Measurement.user_id == user_id, Measurement.created_at >= since)
        .order_by(Measurement.created_at.asc())
    ).all()

def plot_chart(measures: List[Measurement], title: str) -> Optional[io.BytesIO]:
    if not measures:
        return None
    times = [m.created_at for m in measures]
    sys = [m.systolic for m in measures if m.systolic is not None]
    dia = [m.diastolic for m in measures if m.diastolic is not None]

    # align BP lists to times length (skip Nones)
    sys_series, dia_series, time_bp = [], [], []
    for m in measures:
        if m.systolic is not None and m.diastolic is not None:
            sys_series.append(m.systolic)
            dia_series.append(m.diastolic)
            time_bp.append(m.created_at)

    wts, time_w = [], []
    for m in measures:
        if m.weight is not None:
            wts.append(m.weight)
            time_w.append(m.created_at)

    plt.figure(figsize=(8, 4.5))
    if time_bp:
        plt.plot(time_bp, sys_series, label="Систолическое")
        plt.plot(time_bp, dia_series, label="Диастолическое")
    if time_w:
        ax2 = plt.twinx()
        ax2.plot(time_w, wts, label="Вес (кг)")
        ax2.set_ylabel("Вес (кг)")
    plt.title(title)
    plt.xlabel("Дата/время (Tashkent)")
    plt.ylabel("Давление (мм рт.ст.)")
    plt.legend(loc="best")
    plt.tight_layout()

    buf = io.BytesIO()
    plt.savefig(buf, format="png")
    plt.close()
    buf.seek(0)
    return buf

# ------------------ Recommendations ----------------

def short_tip(systolic: Optional[int], diastolic: Optional[int], weight: Optional[float]) -> str:
    tips = []
    if systolic and diastolic:
        if systolic >= 180 or diastolic >= 120:
            tips.append("⚠️ Очень высокое давление. Измерьте повторно через 5–10 минут в покое. Если сохраняется — обращайтесь к врачу.")
        elif systolic >= 160 or diastolic >= 100:
            tips.append("Высокое давление. Проверьте соль, стресс и сон сегодня. Желательно обсудить терапию с врачом.")
        elif systolic >= 140 or diastolic >= 90:
            tips.append("Погранично-высокое. Больше воды, меньше соли, 30–40 минут ходьбы.")
        else:
            tips.append("Отлично! Продолжайте режим.")
    if weight:
        tips.append("Цель: −0.5 кг/неделю. Малые шаги дают большой эффект на давление.")
    return "\n".join(tips)

# ===================== Handlers =====================
HELP_TEXT = """Я фиксирую давление и вес, строю графики и экспортирую данные.

Как вводить данные:
• 130/85 102      — давление и вес
• 120-80          — только давление
• вес 102.5       — только вес

Команды:
/start   — начало работы
/help    — справка
/last5   — последние 5 дней (сводка)
/chart5  — график за 5 дней
/chart7  — график за неделю
/chart30 — график за месяц
/chart365— график за год
/export7 — экспорт CSV за 7 дней
/export30— экспорт CSV за месяц
/export365— экспорт CSV за год
"""


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await get_or_create_user(update)
    if user.approved:
        await update.message.reply_text("Добро пожаловать! Доступ уже активен.\n\n" + HELP_TEXT)
    else:
        await notify_admin_request(user, context)
        await update.message.reply_text("Привет! Это приватный бот. Я отправил запрос администратору. После одобрения сможете пользоваться.")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await ensure_approved(update, context)
    if not user:
        return
    await update.message.reply_text(HELP_TEXT)

async def last5(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await ensure_approved(update, context)
    if not user:
        return
    # собираем за последние 5 дней и агрегируем в python, чтобы работать и с SQLite, и с Postgres
    since = datetime.now(tz=TZ) - timedelta(days=5)
    with Session(engine) as s:
        rows = s.scalars(
            select(Measurement).where(
                Measurement.user_id == user.id,
                Measurement.created_at >= since
            ).order_by(Measurement.created_at.asc())
        ).all()
    if not rows:
        await update.message.reply_text("Данных за последние 5 дней нет.")
        return
    bucket = {}
    for m in rows:
        d = m.created_at.astimezone(TZ).date().isoformat()
        if d not in bucket:
            bucket[d] = {"s": [], "d": [], "w": []}
        if m.systolic is not None:
            bucket[d]["s"].append(m.systolic)
        if m.diastolic is not None:
            bucket[d]["d"].append(m.diastolic)
        if m.weight is not None:
            bucket[d]["w"].append(m.weight)
    days_sorted = sorted(bucket.keys())
    lines = ["Последние 5 дней (средние):"]
    for d in days_sorted:
        s_vals, d_vals, w_vals = bucket[d]["s"], bucket[d]["d"], bucket[d]["w"]
        s_avg = round(sum(s_vals)/len(s_vals)) if s_vals else None
        d_avg = round(sum(d_vals)/len(d_vals)) if d_vals else None
        w_avg = round(sum(w_vals)/len(w_vals), 1) if w_vals else None
        n = len(s_vals) + len(d_vals) + len(w_vals)
        lines.append(f"{d}: {s_avg or '-'} / {d_avg or '-'} мм рт.ст., вес: {w_avg or '-'} кг (n={n})")
    await update.message.reply_text("\n".join(lines))

async def chart(update: Update, context: ContextTypes.DEFAULT_TYPE, days: int, title: str):
    user = await ensure_approved(update, context)
    if not user:
        return
    with Session(engine) as s:
        measures = fetch_measurements(s, user.id, days)
    buf = plot_chart(measures, title)
    if not buf:
        await update.message.reply_text("Недостаточно данных для графика.")
        return
    await update.message.reply_photo(photo=InputFile(buf, filename="chart.png"))

async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE, days: int):
    user = await ensure_approved(update, context)
    if not user:
        return
    with Session(engine) as s:
        since = datetime.now(tz=TZ) - timedelta(days=days)
        rows = s.scalars(
            select(Measurement).where(Measurement.user_id == user.id, Measurement.created_at >= since).order_by(Measurement.created_at.asc())
        ).all()
    if not rows:
        await update.message.reply_text("Нет данных за выбранный период.")
        return
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["datetime_tashkent", "systolic", "diastolic", "weight_kg"])
    for m in rows:
        writer.writerow([m.created_at.strftime("%Y-%m-%d %H:%M"), m.systolic or "", m.diastolic or "", ("{:.1f}".format(m.weight) if m.weight is not None else "")])
    data = io.BytesIO(buf.getvalue().encode("utf-8"))
    data.seek(0)
    await update.message.reply_document(document=InputFile(data, filename="export.csv"))

# -------------- Data input (free-form) --------------
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = await ensure_approved(update, context)
    if not user:
        return
    text = (update.message.text or "").strip()

    sys, dia, wt = None, None, None
    m = BP_REGEX.match(text)
    if m:
        sys = int(m.group(1))
        dia = int(m.group(2))
        if m.group(3):
            wt = float(m.group(3).replace(",", "."))
    else:
        m2 = WEIGHT_REGEX.match(text)
        if m2:
            wt = float(m2.group(1).replace(",", "."))
        else:
            # fallback heuristics: only BP or only weight number
            m3 = ONLY_BPNUM.match(text)
            if m3:
                sys = int(m3.group(1))
                dia = int(m3.group(2))
            else:
                m4 = ONLY_WTNUM.match(text)
                if m4 and 30 <= float(m4.group(1).replace(",", ".")) <= 300:
                    wt = float(m4.group(1).replace(",", "."))

    if sys is None and dia is None and wt is None:
        await update.message.reply_text("Не распознал данные. Примеры: 130/85 102, 120-80, вес 102.5. Команда: /help")
        return

    # Save measurement
    with Session(engine) as s:
        me = s.scalar(select(User).where(User.tg_id == update.effective_user.id))
        rec = Measurement(user_id=me.id, systolic=sys, diastolic=dia, weight=wt, created_at=datetime.now(tz=TZ))
        s.add(rec)
        s.commit()

    reply = ["Записал: "]
    if sys is not None and dia is not None:
        reply.append(f"АД {sys}/{dia} мм рт.ст.")
    if wt is not None:
        reply.append(f"вес {wt:.1f} кг")
    tip = short_tip(sys, dia, wt)
    if tip:
        reply.append("\n" + tip)
    await update.message.reply_text(" ".join(reply))

# -------------- Admin callbacks --------------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.callback_query.answer("Только админ может это делать.", show_alert=True)
        return
    data = update.callback_query.data or ""
    if data.startswith("approve:"):
        tg_id = int(data.split(":", 1)[1])
        with Session(engine) as s:
            u = s.scalar(select(User).where(User.tg_id == tg_id))
            if u:
                u.approved = True
                s.commit()
        await update.callback_query.answer("Одобрено")
        try:
            await context.bot.send_message(chat_id=tg_id, text="✅ Доступ к боту одобрен. Добро пожаловать! Напишите ‘120/80 102’.")
        except Exception:
            pass
    elif data.startswith("reject:"):
        tg_id = int(data.split(":", 1)[1])
        with Session(engine) as s:
            u = s.scalar(select(User).where(User.tg_id == tg_id))
            if u:
                u.approved = False
                s.commit()
        await update.callback_query.answer("Отклонено")
        try:
            await context.bot.send_message(chat_id=tg_id, text="🚫 Доступ отклонён администратором.")
        except Exception:
            pass

# -------------- Command wrappers -------------------
async def chart5(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await chart(update, context, days=5, title="График: последние 5 дней")

async def chart7(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await chart(update, context, days=7, title="График: неделя")

async def chart30(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await chart(update, context, days=30, title="График: месяц")

async def chart365(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await chart(update, context, days=365, title="График: год")

async def export7(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await export_csv(update, context, days=7)

async def export30(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await export_csv(update, context, days=30)

async def export365(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await export_csv(update, context, days=365)

# ===================== Main ========================

def main():
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("last5", last5))
    app.add_handler(CommandHandler("chart5", chart5))
    app.add_handler(CommandHandler("chart7", chart7))
    app.add_handler(CommandHandler("chart30", chart30))
    app.add_handler(CommandHandler("chart365", chart365))
    app.add_handler(CommandHandler("export7", export7))
    app.add_handler(CommandHandler("export30", export30))
    app.add_handler(CommandHandler("export365", export365))

    app.add_handler(CallbackQueryHandler(on_callback))

    # free-form text for data input
    app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), on_text))

    logger.info("Bot is starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()

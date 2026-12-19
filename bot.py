import asyncio
import hashlib
import hmac
import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Set

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from telegram import Update
from telegram.error import NetworkError, TimedOut
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ai_agent import (
    answer_audio_question,
    ask_financial_ai,
    generate_monthly_cashflow_report,
)
from config import (
    ALLOWED_TELEGRAM_USER_IDS,
    CRON_SECRET,
    EMAIL_SYNC_INTERVAL_SECONDS,
    GMAIL_APP_PASSWORD,
    IS_VERCEL,
    SHORTCUT_API_TOKEN,
    TELEGRAM_BOT_TOKEN,
    WEBHOOK_URL,
)
from database import get_bot_state, init_db, run_read_only_sql, set_bot_state
from gmail_sync import sync_from_gmail_imap
from notification_parser import parse_and_ingest_mybca_notification
from statement_parser import (
    detect_statement_mime_type,
    format_statement_sync_summary,
    parse_and_ingest_statement_file,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("google_genai").setLevel(logging.WARNING)
logger = logging.getLogger("mybca-bot")

# Simple in-memory conversation memory per Telegram user or iOS Shortcut session
USER_HISTORY: Dict[int | str, List[Dict[str, str]]] = {}
SYNC_LOCK = asyncio.Lock()

# Seconds allowed for Telegram Bot API calls and file downloads (PTB's default is only 5s).
TELEGRAM_HTTP_TIMEOUT = 60.0


async def download_telegram_file_bytes(media, attempts: int = 3) -> bytes:
    """Downloads a Telegram voice/audio/document file with generous timeouts and retries on transient errors."""
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            tg_file = await media.get_file(read_timeout=TELEGRAM_HTTP_TIMEOUT, connect_timeout=15.0)
            return bytes(
                await tg_file.download_as_bytearray(
                    read_timeout=TELEGRAM_HTTP_TIMEOUT,
                    connect_timeout=15.0,
                )
            )
        except (TimedOut, NetworkError) as e:
            last_err = e
            logger.warning("Telegram file download attempt %d/%d failed: %s", attempt, attempts, e)
            await asyncio.sleep(1.5 * attempt)
    raise last_err if last_err else RuntimeError("Telegram file download failed.")


def _append_history(session_key: int | str, question: str, answer: str) -> None:
    history = USER_HISTORY.setdefault(session_key, [])
    history.append({"role": "user", "text": question})
    history.append({"role": "model", "text": answer})
    if len(history) > 12:
        del history[:-12]


def _shortcut_api_token() -> str:
    """Returns the bearer token protecting `/api/ask` for iPhone Shortcuts."""
    if SHORTCUT_API_TOKEN:
        return SHORTCUT_API_TOKEN
    if TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_IDS:
        return hmac.new(
            TELEGRAM_BOT_TOKEN.encode("utf-8"),
            b"ios-shortcut-api-v1",
            hashlib.sha256,
        ).hexdigest()[:32]
    return ""


def is_authorized(user_id: int) -> bool:
    if not ALLOWED_TELEGRAM_USER_IDS:
        return True
    return user_id in ALLOWED_TELEGRAM_USER_IDS


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_authorized(user.id):
        await update.message.reply_text("⛔ Unauthorized user.")
        return

    msg = (
        f"👋 Halo *{user.first_name}*! Your *myBCA & PasporBCA Financial AI* is ready.\n\n"
        f"🔑 Your Telegram User ID: `{user.id}`\n\n"
        "💬 *What you can ask or do:*\n"
        "• _\"Show my November 2026 cashflow breakdown by category\"_\n"
        "• _\"How can I reduce my food & beverage spendings?\"_\n"
        "• _\"How much did I spend in Japan vs Indonesia in October?\"_\n"
        "• _\"+5,000,000 salary from company\"_ (logs incoming money)\n"
        "• _\"Categorize GOPAY TOPUP as Transportation & Travel\"_\n"
        "• 📄 *Send a myBCA e-Statement PDF, Mutasi, or notification screenshot* to sync money-in, transfers, top-ups & exact FX rates!\n"
        "• 🎙 *Send a voice recording / audio note* to ask questions or log expenses hands-free!\n\n"
        "🛠 *Commands:*\n"
        "`/summary` — Current month spending & income summary\n"
        "`/monthly` — Previous month cashflow report & next-month advice (or `/monthly YYYY-MM`)\n"
        "`/sync` — Pull BCA, PasporBCA & Google receipt emails from Gmail\n"
        "`/shortcut` — iPhone Shortcuts & myBCA notification webhook setup\n"
        "`/clear` — Reset chat memory"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


def split_telegram_text(text: str, limit: int = 4000) -> List[str]:
    """Splits long AI responses cleanly so they never exceed Telegram's 4096-char limit."""
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    return chunks


async def edit_with_long_response(thinking_msg, update: Update, text: str) -> None:
    """Edits the thinking placeholder with the first chunk and sends follow-up messages if >4096 chars."""
    chunks = split_telegram_text(text)
    await thinking_msg.edit_text(chunks[0])
    for extra in chunks[1:]:
        await update.message.reply_text(extra)


async def summary_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    thinking_msg = await update.message.reply_text("💭 Generating monthly cashflow summary...")
    try:
        answer = await asyncio.to_thread(
            ask_financial_ai,
            "Give me a clean summary of my latest month's cashflow (total spending, total income if any, and breakdown by category with percentages, plus top 5 largest expenses).",
        )
        await edit_with_long_response(thinking_msg, update, answer)
    except Exception as e:
        await thinking_msg.edit_text(f"⚠️ Error: {e}")


async def monthly_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Generates the previous month's (or specified YYYY-MM) cashflow summary & improvement report."""
    if not is_authorized(update.effective_user.id):
        return

    now_wib = datetime.now(WIB_TZ)
    prev_dt = now_wib.replace(day=1) - timedelta(days=1)
    target_year, target_month = prev_dt.year, prev_dt.month

    if context.args:
        raw_arg = context.args[0].strip()
        try:
            parts = raw_arg.split("-")
            if len(parts) == 2 and len(parts[0]) == 4:
                y_val, m_val = int(parts[0]), int(parts[1])
                if 2000 <= y_val <= 2100 and 1 <= m_val <= 12:
                    target_year, target_month = y_val, m_val
        except ValueError:
            pass

    month_label = datetime(target_year, target_month, 1).strftime("%B %Y")
    thinking_msg = await update.message.reply_text(f"📊 Generating {month_label} cashflow report & advice...")
    try:
        report = await asyncio.to_thread(generate_monthly_cashflow_report, target_year, target_month)
        await edit_with_long_response(thinking_msg, update, report)
    except Exception as e:
        logger.exception("Monthly report generation error")
        await thinking_msg.edit_text(f"⚠️ Could not generate monthly report: {e}")


async def sync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return
    limit: int | None = None
    if context.args:
        try:
            parsed_limit = int(context.args[0])
            if parsed_limit > 0:
                limit = parsed_limit
        except ValueError:
            pass

    status_msg = await update.message.reply_text(
        "🔄 Syncing BCA, PasporBCA & Google receipt emails from Gmail...(this may take a while)"
    )
    try:
        async with SYNC_LOCK:
            stats = await asyncio.to_thread(sync_from_gmail_imap, limit)
        logger.info(
            "Manual Telegram /sync (limit=%s): scanned=%d inserted=%d skipped=%d",
            limit if limit is not None else "all",
            stats["scanned"],
            stats["inserted"],
            stats["skipped_duplicates"],
        )
        await status_msg.edit_text(
            f"✅ *Gmail Sync Complete!*\n"
            f"• Emails scanned: `{stats['scanned']}`\n"
            f"• New transactions added: `{stats['inserted']}`\n"
            f"• Duplicates skipped: `{stats['skipped_duplicates']}`",
            parse_mode="Markdown",
        )
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Sync error: {e}")


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    USER_HISTORY.pop(update.effective_user.id, None)
    await update.message.reply_text("🧹 Chat memory cleared!")


async def shortcut_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Displays authenticated endpoint details for iPhone Apple Shortcuts setup."""
    if not is_authorized(update.effective_user.id):
        await update.message.reply_text("⛔ Unauthorized user.")
        return
    token = _shortcut_api_token()
    if not token:
        await update.message.reply_text(
            "⚠️ Set `ALLOWED_TELEGRAM_USER_IDS` or `SHORTCUT_API_TOKEN` in Render Environment first "
            "to enable the iPhone Shortcut endpoint securely.",
            parse_mode="Markdown",
        )
        return

    base_url = WEBHOOK_URL or "https://your-render-service.onrender.com"
    endpoint = f"{base_url}/api/ask"
    notif_endpoint = f"{base_url}/api/notification"
    msg = (
        "📱 *Shortcuts & myBCA Notification Automation Setup*\n\n"
        f"• Ask/Ingest URL: `{endpoint}`\n"
        f"• Notification URL: `{notif_endpoint}`\n"
        "• Method: `POST`\n"
        f"• Header `Authorization`: `{token}`\n\n"
        "1️⃣ *Ask AI (iPhone Voice / Text):*\n"
        "• Request Body: `JSON` (`question`: `Provided Input` / `Dictated Text`)\n"
        "• `Get Value` for `answer` -> `Show Result`\n\n"
        "2️⃣ *1-Tap Screenshot Sync (myBCA Notification Banner / Inbox / Mutasi):*\n"
        "• Action 1: `Take Screenshot` (on Lock Screen myBCA alerts, myBCA Notifikasi inbox, or Mutasi)\n"
        "• Action 2: `Get Contents of URL` (`POST`, Header `Authorization`, Request Body: `File` -> `Screenshot`)\n"
        "• Action 3: `Get Value` for `answer` -> `Show Result`\n\n"
        "3️⃣ *Auto-Forward myBCA Push Notifications (Android MacroDroid / Tasker or Text):*\n"
        f"• URL: `{notif_endpoint}` (`POST`, Header `Authorization`)\n"
        "• JSON Body: `{\"title\": \"[not_title]\", \"text\": \"[notification]\"}`\n"
        "• Automatically captures money-in, money-out, transfers & top-ups with Gmail dedup!\n\n"
        "💡 _Tip: Pair with iPhone Back Tap / Action Button, or MacroDroid Notification Trigger on Android!_"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Transcribes Telegram voice messages / audio files with Gemini and answers via the AI agent."""
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("⛔ Unauthorized user.")
        return

    media = update.message.voice or update.message.audio
    if not media:
        return
    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await update.message.reply_text("⚠️ Audio file is larger than 20 MB.")
        return

    mime_type = getattr(media, "mime_type", None) or "audio/ogg"
    filename = getattr(media, "file_name", "") or ""
    thinking_msg = await update.message.reply_text("🎙 Listening to your voice message...")
    try:
        audio_bytes = await download_telegram_file_bytes(media)
        history = list(USER_HISTORY.get(uid, []))
        result = await asyncio.to_thread(
            answer_audio_question,
            audio_bytes,
            mime_type,
            history,
            filename,
        )
        _append_history(uid, result["transcript"], result["answer"])
        reply_text = f"🎙 Heard: \"{result['transcript']}\"\n\n{result['answer']}"
        await edit_with_long_response(thinking_msg, update, reply_text)
    except Exception as e:
        logger.exception("Voice/audio processing error")
        await thinking_msg.edit_text(f"⚠️ Could not process audio: {e}")


async def handle_document_or_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles myBCA e-Statement PDF uploads or transfer/receipt screenshots."""
    if not is_authorized(update.effective_user.id):
        return

    status_msg = await update.message.reply_text("📄 Analyzing your myBCA document/screenshot with Gemini AI...")
    try:
        if update.message.document:
            doc = update.message.document
            mime_type = doc.mime_type or "application/pdf"
            file_bytes = await download_telegram_file_bytes(doc)
        else:
            photo = update.message.photo[-1]
            mime_type = "image/jpeg"
            file_bytes = await download_telegram_file_bytes(photo)

        result = await asyncio.to_thread(parse_and_ingest_statement_file, file_bytes, mime_type)
        summary_md = format_statement_sync_summary(result, markdown=True)
        await status_msg.edit_text(summary_md, parse_mode="Markdown")
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Could not parse file: {e}")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if not is_authorized(uid):
        await update.message.reply_text("⛔ Unauthorized user.")
        return

    question = update.message.text.strip()
    history = list(USER_HISTORY.get(uid, []))

    thinking_msg = await update.message.reply_text("💭 Analyzing your transactions...")
    try:
        answer = await asyncio.to_thread(ask_financial_ai, question, history)
        _append_history(uid, question, answer)
        await edit_with_long_response(thinking_msg, update, answer)
    except Exception as e:
        await thinking_msg.edit_text(f"⚠️ Error: {e}")


def _webhook_secret() -> str:
    """Derives a stable Telegram-compatible secret token ([A-Za-z0-9_-]) from the bot token."""
    if not TELEGRAM_BOT_TOKEN:
        return ""
    return hashlib.sha256(TELEGRAM_BOT_TOKEN.encode("utf-8")).hexdigest()[:32]


def _register_handlers(app_instance: Application) -> None:
    app_instance.add_handler(CommandHandler("start", start_cmd))
    app_instance.add_handler(CommandHandler("summary", summary_cmd))
    app_instance.add_handler(CommandHandler("monthly", monthly_cmd))
    app_instance.add_handler(CommandHandler("sync", sync_cmd))
    app_instance.add_handler(CommandHandler("shortcut", shortcut_cmd))
    app_instance.add_handler(CommandHandler("clear", clear_cmd))
    app_instance.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice_or_audio))
    app_instance.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, handle_document_or_photo))
    app_instance.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))


WIB_TZ = timezone(timedelta(hours=7))
MONTHLY_REMINDER_STATE_KEY = "monthly_cashflow_report_last_sent"


async def maybe_send_monthly_cashflow_report(now_wib: datetime | None = None) -> bool:
    """
    Sends a once-per-month Telegram cashflow summary & improvement report on the 1st day
    of each month (>= 09:00 WIB) covering the previous month's Money In, Money Out, categories,
    and AI coaching for the upcoming month (with a note about the Rp 20,000 monthly admin fee).
    Persists the sent YYYY-MM month in `bot_state` so Render restarts never duplicate alerts.
    """
    if not telegram_app or not ALLOWED_TELEGRAM_USER_IDS:
        return False

    current = now_wib or datetime.now(WIB_TZ)
    if current.day != 1 or current.hour < 9:
        return False

    current_ym = current.strftime("%Y-%m")
    last_sent = await asyncio.to_thread(get_bot_state, MONTHLY_REMINDER_STATE_KEY)
    if last_sent == current_ym:
        return False

    prev_dt = current.replace(day=1) - timedelta(days=1)
    report_text = await asyncio.to_thread(
        generate_monthly_cashflow_report,
        prev_dt.year,
        prev_dt.month,
    )
    chunks = split_telegram_text(report_text)

    sent_any = False
    for uid in ALLOWED_TELEGRAM_USER_IDS:
        try:
            for chunk in chunks:
                await telegram_app.bot.send_message(chat_id=uid, text=chunk)
            sent_any = True
        except Exception as e:
            logger.warning("Failed sending monthly cashflow report to user %s: %s", uid, e)

    if sent_any:
        await asyncio.to_thread(set_bot_state, MONTHLY_REMINDER_STATE_KEY, current_ym)
        logger.info(
            "Sent monthly cashflow report for %s-%02d (%s)",
            prev_dt.year,
            prev_dt.month,
            current_ym,
        )
    return sent_any


# Backward-compatible alias
maybe_send_monthly_statement_reminder = maybe_send_monthly_cashflow_report


async def periodic_gmail_sync_task() -> None:
    """Background task that backfills full history on startup, polls Gmail, and triggers monthly reminders."""
    is_first_run = True
    while True:
        if GMAIL_APP_PASSWORD:
            try:
                limit: int | None = None if is_first_run else 50
                async with SYNC_LOCK:
                    stats = await asyncio.to_thread(sync_from_gmail_imap, limit)
                if is_first_run or stats["inserted"] > 0:
                    logger.info(
                        "Gmail sync (limit=%s): scanned=%d inserted=%d skipped=%d",
                        limit if limit is not None else "all",
                        stats["scanned"],
                        stats["inserted"],
                        stats["skipped_duplicates"],
                    )
            except Exception as e:
                logger.warning("Background Gmail sync warning: %s", e)
            is_first_run = False

        if telegram_app and not TELEGRAM_READY.is_set():
            try:
                await asyncio.wait_for(TELEGRAM_READY.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                pass

        try:
            await maybe_send_monthly_cashflow_report()
        except Exception as e:
            logger.warning("Monthly cashflow report check warning: %s", e)

        await asyncio.sleep(EMAIL_SYNC_INTERVAL_SECONDS)


telegram_app: Application | None = None
bg_sync_task: asyncio.Task | None = None
tg_boot_task: asyncio.Task | None = None
TELEGRAM_READY = asyncio.Event()
TELEGRAM_INIT_LOCK = asyncio.Lock()
PENDING_WEBHOOK_TASKS: Set[asyncio.Task] = set()
PROCESSED_UPDATE_IDS: List[int] = []
WEBHOOK_STATE_KEY = "telegram_webhook_url"


def _build_telegram_app(webhook_mode: bool) -> Application:
    """Builds the python-telegram-bot Application with generous timeouts for file downloads."""
    builder = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .request(
            HTTPXRequest(
                connection_pool_size=32,
                read_timeout=TELEGRAM_HTTP_TIMEOUT,
                write_timeout=TELEGRAM_HTTP_TIMEOUT,
                connect_timeout=15.0,
                pool_timeout=15.0,
                media_write_timeout=TELEGRAM_HTTP_TIMEOUT,
            )
        )
    )
    app_instance = builder.updater(None).build() if webhook_mode else builder.build()
    _register_handlers(app_instance)
    return app_instance


async def _ensure_telegram_initialized() -> Application | None:
    """Lazily initializes `telegram_app` once per warm serverless or container instance."""
    global telegram_app
    if not TELEGRAM_BOT_TOKEN:
        return None
    if telegram_app and TELEGRAM_READY.is_set():
        return telegram_app

    async with TELEGRAM_INIT_LOCK:
        if telegram_app and TELEGRAM_READY.is_set():
            return telegram_app
        if telegram_app is None:
            telegram_app = _build_telegram_app(webhook_mode=bool(WEBHOOK_URL or IS_VERCEL))
        if not TELEGRAM_READY.is_set():
            await telegram_app.initialize()
            await telegram_app.start()
            TELEGRAM_READY.set()
    return telegram_app


async def _sync_telegram_webhook_if_needed(force: bool = False) -> Dict[str, object]:
    """Registers the Telegram webhook URL once per deployment host (tracked in `bot_state`)."""
    if not TELEGRAM_BOT_TOKEN or not WEBHOOK_URL:
        return {"synced": False, "reason": "missing TELEGRAM_BOT_TOKEN or WEBHOOK_URL"}

    webhook_target = f"{WEBHOOK_URL}/telegram-webhook"
    if not force:
        try:
            saved = await asyncio.to_thread(get_bot_state, WEBHOOK_STATE_KEY)
            if saved == webhook_target:
                return {"synced": False, "url": webhook_target, "already_registered": True}
        except Exception as e:
            logger.warning("Could not read webhook state from DB: %s", e)

    app_instance = await _ensure_telegram_initialized()
    if not app_instance:
        return {"synced": False, "reason": "telegram app unavailable"}

    await app_instance.bot.set_webhook(
        url=webhook_target,
        secret_token=_webhook_secret(),
        drop_pending_updates=False,
        read_timeout=20.0,
        connect_timeout=15.0,
    )
    try:
        await asyncio.to_thread(set_bot_state, WEBHOOK_STATE_KEY, webhook_target)
    except Exception as e:
        logger.warning("Could not persist webhook state to DB: %s", e)
    logger.info("Telegram webhook registered: %s", webhook_target)
    return {"synced": True, "url": webhook_target}


async def _process_webhook_update(update: Update) -> None:
    try:
        if telegram_app:
            await telegram_app.process_update(update)
    except Exception:
        logger.exception("Error processing Telegram webhook update")


async def _init_telegram_app_resilient(app_instance: Application, webhook_url: str) -> None:
    """Initializes Telegram in the background with retries so cold starts never block container wake-up."""
    global TELEGRAM_READY
    for attempt in range(1, 6):
        try:
            await app_instance.initialize()
            await app_instance.start()
            if webhook_url:
                webhook_target = f"{webhook_url}/telegram-webhook"
                await app_instance.bot.set_webhook(
                    url=webhook_target,
                    secret_token=_webhook_secret(),
                    drop_pending_updates=False,
                    read_timeout=20.0,
                    connect_timeout=15.0,
                )
                try:
                    await asyncio.to_thread(set_bot_state, WEBHOOK_STATE_KEY, webhook_target)
                except Exception:
                    pass
                logger.info("Telegram bot started in WEBHOOK mode: %s", webhook_target)
            else:
                await app_instance.bot.delete_webhook(drop_pending_updates=False)
                await app_instance.updater.start_polling(drop_pending_updates=True)
                logger.info("Telegram bot started in POLLING mode.")
            TELEGRAM_READY.set()
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            wait_s = min(30.0, 2.0 * attempt)
            logger.warning(
                "Telegram startup attempt %d/5 failed (%s); retrying in %.0fs",
                attempt,
                e,
                wait_s,
            )
            await asyncio.sleep(wait_s)
    logger.error("Telegram bot failed to initialize after 5 attempts; web server remains healthy.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global telegram_app, bg_sync_task, tg_boot_task
    TELEGRAM_READY.clear()

    # Never let a transient Supabase blip abort startup.
    try:
        await asyncio.to_thread(init_db)
    except Exception as e:
        logger.warning("Startup init_db warning (will retry on first request): %s", e)

    if IS_VERCEL:
        # On Vercel serverless (Fluid Compute), Telegram initializes lazily per warm instance and
        # Gmail polling + monthly reports run via `/api/cron-sync` (UptimeRobot or Vercel Cron).
        logger.info("Running in Vercel serverless mode (WEBHOOK_URL=%s)", WEBHOOK_URL or "<unset>")
    else:
        if TELEGRAM_BOT_TOKEN:
            telegram_app = _build_telegram_app(webhook_mode=bool(WEBHOOK_URL))
            tg_boot_task = asyncio.create_task(_init_telegram_app_resilient(telegram_app, WEBHOOK_URL))
        else:
            logger.warning("TELEGRAM_BOT_TOKEN not set yet. Running web server only.")
        bg_sync_task = asyncio.create_task(periodic_gmail_sync_task())

    yield

    for task in (tg_boot_task, bg_sync_task):
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
    if PENDING_WEBHOOK_TASKS:
        await asyncio.wait(list(PENDING_WEBHOOK_TASKS), timeout=20.0)
    if telegram_app:
        try:
            if telegram_app.updater and telegram_app.updater.running:
                await telegram_app.updater.stop()
            if telegram_app.running:
                await telegram_app.stop()
            if TELEGRAM_READY.is_set():
                await telegram_app.shutdown()
        except Exception as e:
            logger.warning("Telegram shutdown warning: %s", e)


app = FastAPI(title="myBCA & PasporBCA Financial AI Bot", lifespan=lifespan)


@app.post("/telegram-webhook")
async def telegram_webhook(request: Request):
    """Receives Telegram webhook POSTs cleanly (awaits inline on Vercel serverless, background on containers)."""
    if not TELEGRAM_BOT_TOKEN:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured.")
    expected_secret = _webhook_secret()
    if expected_secret:
        header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header_secret, expected_secret):
            raise HTTPException(status_code=403, detail="Invalid webhook secret.")

    if IS_VERCEL:
        app_instance = await _ensure_telegram_initialized()
        if not app_instance:
            raise HTTPException(status_code=503, detail="Telegram bot could not initialize.")
    else:
        if not telegram_app:
            raise HTTPException(status_code=503, detail="Telegram bot is not configured.")
        if not TELEGRAM_READY.is_set():
            try:
                await asyncio.wait_for(TELEGRAM_READY.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                raise HTTPException(status_code=503, detail="Telegram bot is still initializing.")

    payload = await request.json()
    update = Update.de_json(payload, telegram_app.bot)
    if update is not None:
        uid = getattr(update, "update_id", None)
        if uid is not None:
            if uid in PROCESSED_UPDATE_IDS:
                return {"ok": True, "duplicate": True}
            PROCESSED_UPDATE_IDS.append(uid)
            if len(PROCESSED_UPDATE_IDS) > 200:
                del PROCESSED_UPDATE_IDS[:-200]

        if IS_VERCEL:
            # Serverless freezes immediately after returning, so process the update before responding.
            await _process_webhook_update(update)
        else:
            task = asyncio.create_task(_process_webhook_update(update))
            PENDING_WEBHOOK_TASKS.add(task)
            task.add_done_callback(PENDING_WEBHOOK_TASKS.discard)
    return {"ok": True}


def _extract_bearer_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return (
        auth_header
        or request.headers.get("X-Api-Key", "").strip()
        or request.query_params.get("token", "").strip()
    )


def _authorize_cron_or_api(request: Request) -> None:
    expected_tokens = [t for t in (_shortcut_api_token(), CRON_SECRET) if t]
    if not expected_tokens:
        raise HTTPException(
            status_code=503,
            detail="Endpoint is disabled until SHORTCUT_API_TOKEN, CRON_SECRET, or ALLOWED_TELEGRAM_USER_IDS is configured.",
        )
    provided = _extract_bearer_token(request)
    if not provided or not any(hmac.compare_digest(provided, tok) for tok in expected_tokens):
        raise HTTPException(status_code=401, detail="Invalid or missing API/cron token.")


@app.api_route("/api/setup-webhook", methods=["GET", "POST"])
async def api_setup_webhook(request: Request):
    """Registers the Telegram webhook to this deployment's URL (useful right after a Vercel deploy)."""
    _authorize_cron_or_api(request)
    try:
        res = await _sync_telegram_webhook_if_needed(force=True)
        return {"ok": True, **res}
    except Exception as e:
        logger.exception("Webhook setup error")
        return {"ok": False, "error": str(e)}


@app.api_route("/api/cron-sync", methods=["GET", "POST"])
async def api_cron_sync(request: Request):
    """
    Serverless cron endpoint (ping every 10-15 min via UptimeRobot or Vercel Cron):
    1. Ensures Telegram webhook points to this host (once per deployment URL).
    2. Runs header-prefiltered Gmail IMAP sync (last 50 messages per sender, or full if `?full=1`).
    3. Sends the 1st-of-month AI cashflow report at >= 09:00 WIB (idempotent via `bot_state`).
    """
    _authorize_cron_or_api(request)
    await asyncio.to_thread(init_db)

    webhook_info: Dict[str, object] = {"synced": False}
    if TELEGRAM_BOT_TOKEN and WEBHOOK_URL:
        try:
            webhook_info = await _sync_telegram_webhook_if_needed(force=False)
        except Exception as e:
            logger.warning("Cron webhook sync warning: %s", e)
            webhook_info = {"synced": False, "error": str(e)}

    gmail_stats: Dict[str, object] = {"skipped": True, "reason": "GMAIL_APP_PASSWORD not set"}
    if GMAIL_APP_PASSWORD:
        full_sync = request.query_params.get("full", "").strip().lower() in ("1", "true", "yes")
        limit = None if full_sync else 50
        try:
            async with SYNC_LOCK:
                gmail_stats = await asyncio.to_thread(sync_from_gmail_imap, limit)
        except Exception as e:
            logger.warning("Cron Gmail sync warning: %s", e)
            gmail_stats = {"ok": False, "error": str(e)}

    monthly_sent = False
    if TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_IDS:
        try:
            await _ensure_telegram_initialized()
            monthly_sent = await maybe_send_monthly_cashflow_report()
        except Exception as e:
            logger.warning("Cron monthly report check warning: %s", e)

    return {
        "ok": True,
        "runtime": "vercel" if IS_VERCEL else "container",
        "webhook": webhook_info,
        "gmail_sync": gmail_stats,
        "monthly_report_sent": monthly_sent,
    }


def _format_notification_reply(result: Dict[str, object]) -> str:
    if result.get("ignored"):
        return "Ignored non-transaction notification."
    inserted = int(result.get("inserted") or 0)
    skipped = int(result.get("skipped_duplicates") or 0)
    if inserted == 0:
        return f"Already recorded (skipped {skipped} duplicate notification)."
    items = result.get("inserted_items") or []
    lines = [f"🔔 Synced {inserted} transaction(s) from myBCA Notification:"]
    for tx in items[:6]:
        sign = "+" if tx.get("direction") == "IN" else "-"
        tag = "IN" if tx.get("direction") == "IN" else "OUT"
        party = tx.get("merchant_or_party", "Unknown")
        cat = tx.get("category", "Miscellaneous")
        amt = float(tx.get("amount_idr") or 0.0)
        lines.append(f"• [{tag}] {party} ({cat}): {sign}IDR {amt:,.0f}")
    return "\n".join(lines)


async def _handle_notification_ingest(text: str, title: str = "") -> Dict[str, object]:
    result = await asyncio.to_thread(parse_and_ingest_mybca_notification, text, title)
    answer = _format_notification_reply(result)
    if result.get("inserted", 0) > 0 and TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_IDS:
        try:
            tg = await _ensure_telegram_initialized() if IS_VERCEL else (telegram_app if TELEGRAM_READY.is_set() else None)
            if tg:
                await tg.bot.send_message(chat_id=ALLOWED_TELEGRAM_USER_IDS[0], text=answer)
        except Exception as notify_err:
            logger.warning("Optional Telegram notification confirmation skipped: %s", notify_err)
    return {
        "ok": True,
        "action": "notification",
        "ignored": bool(result.get("ignored")),
        "result": result,
        "answer": answer,
    }


@app.post("/api/notification")
async def api_notification(request: Request):
    """
    Authenticated webhook for real-time myBCA push notification text (MacroDroid / Tasker / Shortcuts).
    Accepts JSON (`{"title": "...", "text": "..."}` or `body`/`message`/`notification`) or `text/plain`.
    """
    expected_token = _shortcut_api_token()
    if not expected_token:
        raise HTTPException(
            status_code=503,
            detail="Notification API is disabled until SHORTCUT_API_TOKEN or ALLOWED_TELEGRAM_USER_IDS is configured.",
        )

    provided_token = _extract_bearer_token(request)
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        raise HTTPException(status_code=401, detail="Invalid or missing API token.")

    content_type = (request.headers.get("Content-Type") or "application/json").split(";")[0].strip().lower()
    title = ""
    text = ""
    if content_type == "text/plain":
        text = (await request.body()).decode("utf-8", errors="replace").strip()
    else:
        try:
            payload = await request.json()
        except Exception:
            raw_txt = (await request.body()).decode("utf-8", errors="replace").strip()
            if not raw_txt:
                raise HTTPException(status_code=400, detail="Expected JSON or plain-text notification body.")
            text = raw_txt
            payload = None
        if isinstance(payload, dict):
            title = str(payload.get("title") or payload.get("app") or "").strip()
            text = str(
                payload.get("text")
                or payload.get("body")
                or payload.get("notification")
                or payload.get("message")
                or ""
            ).strip()
        elif payload is not None:
            raise HTTPException(status_code=400, detail="JSON body must be an object.")

    if not text and not title:
        raise HTTPException(status_code=400, detail="Missing notification text.")

    try:
        return await _handle_notification_ingest(text, title=title)
    except Exception as e:
        logger.exception("Notification ingest error")
        return {"ok": False, "error": str(e), "answer": f"⚠️ Could not process notification: {e}"}


@app.post("/api/ask")
@app.post("/api/ingest")
async def api_ask(request: Request):
    """
    Authenticated HTTP endpoint for iPhone Apple Shortcuts & quick automation:
    - JSON: {"question": "...", "session_id": "iphone"} (or {"action": "sync"})
    - Raw image / PDF (Content-Type: image/*, application/pdf, or auto-detected octet-stream):
      extracts incoming (IN) & outgoing (OUT) transactions with smart deduplication
    - Raw audio (Content-Type: audio/* or application/octet-stream): binary audio body
    """
    expected_token = _shortcut_api_token()
    if not expected_token:
        raise HTTPException(
            status_code=503,
            detail="Shortcut API is disabled until SHORTCUT_API_TOKEN or ALLOWED_TELEGRAM_USER_IDS is configured.",
        )

    provided_token = _extract_bearer_token(request)
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        raise HTTPException(status_code=401, detail="Invalid or missing Shortcut API token.")

    content_type = (request.headers.get("Content-Type") or "application/json").split(";")[0].strip().lower()
    session_id = request.query_params.get("session_id") or "default"
    filename = request.headers.get("X-Filename") or request.headers.get("X-Audio-Filename") or ""

    is_binary_upload = (
        content_type.startswith("image/")
        or content_type == "application/pdf"
        or content_type.startswith("audio/")
        or content_type == "application/octet-stream"
    )
    if is_binary_upload:
        raw_bytes = await request.body()
        if not raw_bytes:
            raise HTTPException(status_code=400, detail="Empty upload body.")
        if len(raw_bytes) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Upload body exceeds 20 MB limit.")

        doc_or_img_mime = detect_statement_mime_type(raw_bytes, mime_type=content_type, filename=filename)
        if doc_or_img_mime:
            try:
                result = await asyncio.to_thread(parse_and_ingest_statement_file, raw_bytes, doc_or_img_mime)
                answer = format_statement_sync_summary(result, markdown=False)
                if TELEGRAM_BOT_TOKEN and ALLOWED_TELEGRAM_USER_IDS:
                    try:
                        tg = await _ensure_telegram_initialized() if IS_VERCEL else (telegram_app if TELEGRAM_READY.is_set() else None)
                        if tg:
                            await tg.bot.send_message(
                                chat_id=ALLOWED_TELEGRAM_USER_IDS[0],
                                text=f"📱 *Synced via iPhone Shortcut*\n\n{format_statement_sync_summary(result, markdown=True)}",
                                parse_mode="Markdown",
                            )
                    except Exception as notify_err:
                        logger.warning("Optional Telegram shortcut notification skipped: %s", notify_err)
                return {"ok": True, "action": "ingest", "result": result, "answer": answer}
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            except Exception as e:
                logger.exception("Shortcut document/image ingest error")
                return {"ok": False, "error": str(e), "answer": f"⚠️ Could not process screenshot/file: {e}"}

        history_key = f"shortcut:{session_id}"
        history = list(USER_HISTORY.get(history_key, []))
        try:
            result = await asyncio.to_thread(
                answer_audio_question,
                raw_bytes,
                "audio/mp4" if content_type == "application/octet-stream" and not filename else content_type,
                history,
                filename,
            )
            _append_history(history_key, result["transcript"], result["answer"])
            return {"ok": True, "transcript": result["transcript"], "answer": result["answer"]}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.exception("Shortcut audio processing error")
            return {"ok": False, "error": str(e), "answer": f"⚠️ Could not process audio: {e}"}

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Expected JSON body or audio/* payload.")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object.")

    raw_session = str(payload.get("session_id") or session_id)
    history_key = f"shortcut:{raw_session}"
    action = str(payload.get("action") or "").strip().lower()
    question = str(payload.get("question") or "").strip()
    notif_text = str(
        payload.get("notification")
        or (payload.get("text") if action == "notification" else "")
        or (payload.get("body") if action == "notification" else "")
        or ""
    ).strip()

    if action == "notification" or notif_text:
        notif_title = str(payload.get("title") or payload.get("app") or "").strip()
        try:
            return await _handle_notification_ingest(notif_text, title=notif_title)
        except Exception as e:
            logger.exception("Shortcut notification ingest error")
            return {"ok": False, "error": str(e), "answer": f"⚠️ Could not process notification: {e}"}

    if action == "sync" or question.lower() == "/sync":
        try:
            async with SYNC_LOCK:
                stats = await asyncio.to_thread(sync_from_gmail_imap, None)
            answer = (
                f"Gmail Sync Complete: scanned {stats['scanned']} emails, "
                f"added {stats['inserted']} new transactions, skipped {stats['skipped_duplicates']} duplicates."
            )
            return {"ok": True, "action": "sync", "stats": stats, "answer": answer}
        except Exception as e:
            logger.exception("Shortcut sync error")
            return {"ok": False, "error": str(e), "answer": f"⚠️ Gmail sync error: {e}"}

    if not question:
        raise HTTPException(status_code=400, detail="Missing 'question' in JSON body.")

    history = list(USER_HISTORY.get(history_key, []))
    try:
        answer = await asyncio.to_thread(ask_financial_ai, question, history)
        _append_history(history_key, question, answer)
        return {"ok": True, "question": question, "answer": answer}
    except Exception as e:
        logger.exception("Shortcut ask_financial_ai error")
        return {"ok": False, "question": question, "error": str(e), "answer": f"⚠️ Temporary AI error: {e}"}


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    """Health check endpoint for Render / UptimeRobot (also keeps Supabase active)."""
    mode = "webhook" if WEBHOOK_URL else ("polling" if TELEGRAM_BOT_TOKEN else "web_only")
    try:
        rows = run_read_only_sql("SELECT COUNT(*) as total_tx FROM transactions;")
        return {
            "status": "ok",
            "service": "mybca-ai-bot",
            "mode": mode,
            "db_connected": True,
            "transactions_count": rows[0]["total_tx"] if rows else 0,
        }
    except Exception as e:
        logger.warning("Health check DB warning: %s", e)
        return {
            "status": "ok",
            "service": "mybca-ai-bot",
            "mode": mode,
            "db_connected": False,
            "error": str(e),
        }


def run_cli_chat():
    """Interactive terminal mode so you can test the AI locally before setting up Telegram."""
    init_db()
    rows = run_read_only_sql("SELECT COUNT(*) as c FROM transactions;")
    count = rows[0]["c"] if rows else 0
    print(f"\n=======================================================")
    print(f"🏦 myBCA & PasporBCA Financial AI — Local CLI Mode")
    print(f"📊 Loaded {count} transactions in database.")
    print(f"Type your question (or 'exit' to quit):")
    print(f"=======================================================\n")

    history: List[Dict[str, str]] = []
    while True:
        try:
            q = input("You > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye!")
            break
        if not q:
            continue
        if q.lower() in ("exit", "quit"):
            break
        try:
            ans = ask_financial_ai(q, history)
            history.append({"role": "user", "text": q})
            history.append({"role": "model", "text": ans})
            print(f"\nAI >\n{ans}\n")
        except Exception as e:
            print(f"\n⚠️ Error: {e}\n")


if __name__ == "__main__":
    if "--cli" in sys.argv:
        logging.getLogger().setLevel(logging.WARNING)
        run_cli_chat()
    else:
        port = int(os.getenv("PORT", "8000"))
        uvicorn.run("bot:app", host="0.0.0.0", port=port, reload=False)

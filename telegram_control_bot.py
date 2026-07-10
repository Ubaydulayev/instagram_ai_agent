"""
Telegram control bot for ig-agent.
Lets you run generate/drain/status/pause/resume/doctor from Telegram,
without touching the terminal.

Setup:
    pip install python-telegram-bot==21.6

Run (from the project root, with venv activated):
    python telegram_control_bot.py

Keep it running with tmux/screen/systemd if you want it always-on.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_CHAT_ID = int(os.environ["TELEGRAM_CHAT_ID"])

# Path to the ig-agent executable inside the venv. Adjust if your venv lives elsewhere.
PROJECT_ROOT = Path(__file__).resolve().parent
IG_AGENT_BIN = PROJECT_ROOT / ".venv" / "bin" / "ig-agent"
if not IG_AGENT_BIN.exists():
    # fall back to PATH lookup (e.g. if run inside an already-activated venv)
    IG_AGENT_BIN = "ig-agent"

MAX_MSG_LEN = 3800  # Telegram hard limit is 4096; leave headroom for formatting


def _only_allowed(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id if update.effective_chat else None
        if chat_id != ALLOWED_CHAT_ID:
            if update.message:
                await update.message.reply_text("Not authorized.")
            return
        return await func(update, context)

    return wrapper


async def run_ig_agent(*args: str, timeout: int = 600) -> str:
    """Run `ig-agent <args>` as a subprocess and return combined stdout+stderr."""
    proc = await asyncio.create_subprocess_exec(
        str(IG_AGENT_BIN),
        *args,
        cwd=PROJECT_ROOT,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return f"⏱ Command timed out after {timeout}s: ig-agent {' '.join(args)}"
    text = out.decode(errors="replace").strip()
    if not text:
        text = "(no output)"
    if len(text) > MAX_MSG_LEN:
        text = "…(truncated)…\n" + text[-MAX_MSG_LEN:]
    return text


def main_menu() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📝 Generate 3", callback_data="generate:3"),
            InlineKeyboardButton("📤 Drain", callback_data="drain"),
        ],
        [
            InlineKeyboardButton("📊 Status", callback_data="status"),
            InlineKeyboardButton("🩺 Doctor", callback_data="doctor"),
        ],
        [
            InlineKeyboardButton("⏸ Pause", callback_data="pause"),
            InlineKeyboardButton("▶️ Resume", callback_data="resume"),
        ],
        [
            InlineKeyboardButton("🔥 Warmup status", callback_data="warmup-status"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


@_only_allowed
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "ig-agent control panel. Choose an action:",
        reply_markup=main_menu(),
    )


@_only_allowed
async def cmd_generate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    count = context.args[0] if context.args else "3"
    await update.message.reply_text(f"Generating {count} post(s)… this can take a couple of minutes.")
    result = await run_ig_agent("generate", "--count", str(count), timeout=900)
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_drain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Posting approved items…")
    result = await run_ig_agent("drain")
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await run_ig_agent("status")
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await run_ig_agent("pause")
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await run_ig_agent("resume")
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_doctor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await run_ig_agent("doctor")
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_warmup(update: Update, context: ContextTypes.DEFAULT_TYPE):
    result = await run_ig_agent("warmup-status")
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.message.chat_id != ALLOWED_CHAT_ID:
        await query.answer("Not authorized.", show_alert=True)
        return
    await query.answer()
    data = query.data

    if data.startswith("generate"):
        count = data.split(":")[1] if ":" in data else "3"
        await query.message.reply_text(f"Generating {count} post(s)…")
        result = await run_ig_agent("generate", "--count", count, timeout=900)
    elif data == "drain":
        await query.message.reply_text("Posting approved items…")
        result = await run_ig_agent("drain")
    elif data == "status":
        result = await run_ig_agent("status")
    elif data == "doctor":
        result = await run_ig_agent("doctor")
    elif data == "pause":
        result = await run_ig_agent("pause")
    elif data == "resume":
        result = await run_ig_agent("resume")
    elif data == "warmup-status":
        result = await run_ig_agent("warmup-status")
    else:
        result = f"Unknown action: {data}"

    await query.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Use /start to see the menu, or one of: /generate [n], /drain, /status, /pause, /resume, /doctor",
    )


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("generate", cmd_generate))
    app.add_handler(CommandHandler("drain", cmd_drain))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("doctor", cmd_doctor))
    app.add_handler(CommandHandler("warmup", cmd_warmup))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    print("Telegram control bot is running. Press Ctrl+C to stop.")
    app.run_polling()


if __name__ == "__main__":
    main()
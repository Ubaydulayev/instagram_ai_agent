"""
Telegram control bot for ig-agent.

Lets you:
  - run generate/drain/status/pause/resume/doctor from Telegram
  - get notified when someone comments on your posts or DMs you
  - pick from AI-suggested reply options (or write your own) and send
    the reply straight from Telegram — nothing is ever sent automatically
    without you tapping a button first.

Setup:
    pip install python-telegram-bot==21.6

Run (from the project root, with venv activated):
    python telegram_control_bot.py

Keep it running with tmux/screen/systemd if you want it always-on.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import uuid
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

PROJECT_ROOT = Path(__file__).resolve().parent
IG_AGENT_BIN = PROJECT_ROOT / ".venv" / "bin" / "ig-agent"
if not IG_AGENT_BIN.exists():
    IG_AGENT_BIN = "ig-agent"

MAX_MSG_LEN = 3800
DB_PATH = PROJECT_ROOT / "data" / "brain.db"
SEEN_FILE = PROJECT_ROOT / "data" / "telegram_seen.json"
POLL_INTERVAL_SECONDS = 180  # check for new comments/DMs every 3 minutes
PINTEREST_TOKEN = os.environ.get("PINTEREST_ACCESS_TOKEN", "")
PINTEREST_DL_DIR = PROJECT_ROOT / "data" / "media" / "pinterest"
IDEAS_INTERVAL_SECONDS = 2.5 * 3600  # Luna sends niche ideas every ~2.5h
JARVIS_HEALTHCHECK_SECONDS = 300     # Jarvis checks for problems every 5 min
FAQ_FILE = PROJECT_ROOT / "data" / "faq_autoreplies.json"
FOLLOWERS_FILE = PROJECT_ROOT / "data" / "telegram_followers_snapshot.json"
FOLLOWERS_CHECK_INTERVAL_SECONDS = 30 * 60  # every 30 minutes

POLLINATIONS_BASE = "https://image.pollinations.ai/prompt/"
IDEAS_MEDIA_DIR = PROJECT_ROOT / "data" / "media" / "ideas"
REPLICATE_API_TOKEN = os.environ.get("REPLICATE_API_TOKEN", "")
REPLICATE_VIDEO_MODEL = os.environ.get("REPLICATE_VIDEO_MODEL", "minimax/video-01")
REPLICATE_SETTINGS_FILE = PROJECT_ROOT / "data" / "replicate_settings.json"

# In-memory store of idea-preview candidates awaiting a 🖼/🎬 pick.
IDEA_PENDING: dict[str, dict] = {}

LUNA_SYSTEM = (
    "Ты — Луна, SMM-специалист, которая ведёт этот Instagram-аккаунт вместе с владельцем. "
    "Ты дружелюбная, толковая, говоришь по-русски простыми словами, без канцелярита. "
    "Владелец описывает, что хочет, обычным языком — ты понимаешь и либо выполняешь действие "
    "через свою команду, либо просто советуешь/обсуждаешь, если он не просит конкретное действие."
)

JARVIS_SYSTEM = (
    "Ты — Джарвис, инженер, который следит за работой Instagram-агента и чинит поломки. "
    "Ты пишешь по-русски, кратко и по делу, как опытный разработчик, который докладывает о статусе."
)

LUNA_HISTORY_FILE = PROJECT_ROOT / "data" / "luna_chat_history.json"
LUNA_HISTORY_LIMIT = 40  # messages (20 exchanges), persisted to disk — survives bot restarts

# In-memory store of pending reply suggestions: {short_id: {...}}
# Lost on restart — fine, worst case is a stale button that no-ops.
PENDING: dict[str, dict] = {}

_ig_client = None  # lazy singleton, created on first poll


# ───────────────────── seen-item bookkeeping ─────────────────────

def _load_seen() -> dict:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text())
        except Exception:
            pass
    return {"comments": [], "dms": []}


def _save_seen(seen: dict) -> None:
    SEEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    # keep the lists from growing forever
    seen["comments"] = seen.get("comments", [])[-500:]
    seen["dms"] = seen.get("dms", [])[-500:]
    seen["posts_notified"] = seen.get("posts_notified", [])[-200:]
    SEEN_FILE.write_text(json.dumps(seen))


# ───────────────────── auth ─────────────────────

def _only_allowed(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id if update.effective_chat else None
        if chat_id != ALLOWED_CHAT_ID:
            if update.message:
                await update.message.reply_text("Нет доступа.")
            return
        return await func(update, context)

    return wrapper


# ───────────────────── ig-agent CLI passthrough ─────────────────────

async def run_ig_agent(*args: str, timeout: int = 600) -> str:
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
        return f"⏱ Команда не ответила за {timeout}с: ig-agent {' '.join(args)}"
    text = out.decode(errors="replace").strip()
    if not text:
        text = "(нет вывода)"
    if len(text) > MAX_MSG_LEN:
        text = "…(обрезано)…\n" + text[-MAX_MSG_LEN:]
    return text


# ───────────────────── db reads (comments / dm history) ─────────────────────

def _query_recent_comments(limit: int = 15) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT username, text, replied, ignored, scraped_at
        FROM inbound_comments
        ORDER BY scraped_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def format_comments_report(rows: list[dict]) -> str:
    if not rows:
        return "Пока нет входящих комментариев в базе."
    lines = ["*Последние комментарии:*\n"]
    for r in rows:
        status = "✅ отвечено" if r["replied"] else ("🚫 проигнорирован" if r["ignored"] else "⏳ ожидает")
        username = r["username"] or "неизвестно"
        text = (r["text"] or "").strip().replace("\n", " ")
        if len(text) > 120:
            text = text[:120] + "…"
        lines.append(f'@{username}: "{text}" — {status}')
    return "\n".join(lines)


# ───────────────────── IG client + LLM helpers (in-process, not subprocess) ─────────────────────

async def _get_ig_client():
    """Lazily create + log in a single shared IGClient for polling."""
    global _ig_client
    if _ig_client is None:
        from instagram_ai_agent.plugins.ig import IGClient

        cl = IGClient()
        await asyncio.to_thread(cl.login)
        _ig_client = cl
    return _ig_client


async def _suggest_replies(original_text: str, *, kind: str, sender: str) -> list[str]:
    """Ask the LLM for 2 short reply options, in Russian (already enforced
    globally in core/llm.py's system-prompt injection)."""
    from instagram_ai_agent.core.llm import generate_json

    label = "комментарий под постом" if kind == "comment" else "личное сообщение"
    prompt = (
        f"Пользователь @{sender} написал {label}: \"{original_text}\"\n\n"
        "Придумай 2 РАЗНЫХ коротких, дружелюбных варианта ответа в духе странички "
        "про личные финансы. Каждый вариант — 1-2 предложения, без канцелярита. "
        'Верни JSON-массив строк: ["вариант 1", "вариант 2"]'
    )
    try:
        result = await generate_json("caption", prompt, expect="array", max_tokens=300, temperature=0.9)
        if isinstance(result, list):
            return [str(x) for x in result[:2]]
    except Exception:
        pass
    return ["(не удалось сгенерировать вариант — напишите свой ответ)"]


def _reply_keyboard(pending_id: str, suggestions: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for i, s in enumerate(suggestions):
        label = s if len(s) <= 40 else s[:37] + "…"
        rows.append([InlineKeyboardButton(f"✅ {label}", callback_data=f"send:{pending_id}:{i}")])
    rows.append([InlineKeyboardButton("✍️ Свой вариант", callback_data=f"custom:{pending_id}")])
    rows.append([InlineKeyboardButton("❌ Пропустить", callback_data=f"skip:{pending_id}")])
    return InlineKeyboardMarkup(rows)


# ───────────────────── background polling loop ─────────────────────

def _query_pending_posts(limit: int = 5) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, format, caption, media_paths, critic_score, created_at
        FROM content_queue
        WHERE status = 'pending_review'
        ORDER BY created_at ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _post_review_keyboard(post_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("✅ Одобрить и опубликовать", callback_data=f"postok:{post_id}")],
        [InlineKeyboardButton("✏️ Изменить текст", callback_data=f"postedit:{post_id}")],
        [InlineKeyboardButton("❌ Отклонить", callback_data=f"postreject:{post_id}")],
    ]
    return InlineKeyboardMarkup(rows)


async def _send_post_for_review(app: Application, post: dict) -> None:
    media_paths = json.loads(post["media_paths"] or "[]")
    caption = post["caption"] or ""
    score = post.get("critic_score")
    score_line = f"\n\n📊 Оценка: {score:.1f}/10" if score is not None else ""
    text = f"🆕 Новый пост ({post['format']}) готов к проверке:\n\n{caption}{score_line}"
    kb = _post_review_keyboard(post["id"])
    if media_paths:
        first = Path(media_paths[0])
        if first.exists():
            try:
                if first.suffix.lower() in (".mp4", ".mov"):
                    await app.bot.send_video(ALLOWED_CHAT_ID, video=first.open("rb"), caption=text, reply_markup=kb)
                else:
                    await app.bot.send_photo(ALLOWED_CHAT_ID, photo=first.open("rb"), caption=text, reply_markup=kb)
                return
            except Exception:
                pass
    await app.bot.send_message(ALLOWED_CHAT_ID, text, reply_markup=kb)


async def _poll_pending_posts(app: Application) -> None:
    from instagram_ai_agent.core import db

    seen = _load_seen()
    seen.setdefault("posts_notified", [])
    rows = _query_pending_posts(limit=10)
    for row in rows:
        pid = row["id"]
        if pid in seen["posts_notified"]:
            continue
        seen["posts_notified"].append(pid)
        await _send_post_for_review(app, row)
    seen["posts_notified"] = seen["posts_notified"][-200:]
    _save_seen(seen)


async def _poll_once(app: Application) -> None:
    from instagram_ai_agent.core import db
    from instagram_ai_agent.workers import comment_replier

    seen = _load_seen()

    # ---- comments on our own posts ----
    try:
        cl = await _get_ig_client()
        await asyncio.to_thread(comment_replier.scrape_recent_posts, cl, 5)
        rows = db.inbound_comments_to_reply(limit=10)
        for row in rows:
            pk = row["comment_pk"]
            if pk in seen["comments"]:
                continue
            seen["comments"].append(pk)

            faq_answer = await _match_faq(row["text"] or "")
            if faq_answer:
                pending_faq = {"kind": "comment", "media_pk": row["media_pk"], "comment_pk": pk}
                try:
                    result = await _send_comment_reply(pending_faq, faq_answer)
                except Exception as e:
                    result = f"❌ Не удалось отправить FAQ-ответ: {e}"
                await app.bot.send_message(
                    ALLOWED_CHAT_ID,
                    f"🌙 Автоответ на частый вопрос от @{row.get('username') or '?'}:\n"
                    f"«{row['text']}»\n\n{result}\nОтвет: «{faq_answer}»",
                )
                continue

            suggestions = await _suggest_replies(row["text"] or "", kind="comment", sender=row.get("username") or "?")
            pid = uuid.uuid4().hex[:10]
            PENDING[pid] = {
                "kind": "comment",
                "media_pk": row["media_pk"],
                "comment_pk": pk,
                "username": row.get("username"),
                "suggestions": suggestions,
            }
            text = (
                f"💬 Новый комментарий от @{row.get('username') or '?'}:\n"
                f"«{row['text']}»\n\nВыберите ответ:"
            )
            await app.bot.send_message(ALLOWED_CHAT_ID, text, reply_markup=_reply_keyboard(pid, suggestions))
    except Exception as e:
        await app.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Ошибка при проверке комментариев: {e}")

    # ---- incoming DMs ----
    try:
        cl = await _get_ig_client()
        own_id = str(getattr(cl.cl, "user_id", "") or "")
        threads = await asyncio.to_thread(cl.cl.direct_threads, amount=20)
        for thread in threads:
            for msg in reversed(thread.messages):
                mid = str(msg.id)
                sender_id = str(msg.user_id)
                if sender_id == own_id:
                    continue
                if mid in seen["dms"]:
                    continue
                seen["dms"].append(mid)
                body = getattr(msg, "text", None) or "(не текстовое сообщение)"
                sender_username = None
                for u in thread.users:
                    if str(u.pk) == sender_id:
                        sender_username = u.username
                        break

                faq_answer = await _match_faq(body)
                if faq_answer:
                    pending_faq = {"kind": "dm", "recipient_id": sender_id}
                    try:
                        result = await _send_dm_reply(pending_faq, faq_answer)
                    except Exception as e:
                        result = f"❌ Не удалось отправить FAQ-ответ: {e}"
                    await app.bot.send_message(
                        ALLOWED_CHAT_ID,
                        f"🌙 Автоответ на частый вопрос от @{sender_username or sender_id}:\n"
                        f"«{body}»\n\n{result}\nОтвет: «{faq_answer}»",
                    )
                    continue

                suggestions = await _suggest_replies(body, kind="dm", sender=sender_username or sender_id)
                pid = uuid.uuid4().hex[:10]
                PENDING[pid] = {
                    "kind": "dm",
                    "thread_id": str(thread.id),
                    "recipient_id": sender_id,
                    "username": sender_username,
                    "suggestions": suggestions,
                }
                text = (
                    f"✉️ Новое сообщение в директ от @{sender_username or sender_id}:\n"
                    f"«{body}»\n\nВыберите ответ:"
                )
                await app.bot.send_message(ALLOWED_CHAT_ID, text, reply_markup=_reply_keyboard(pid, suggestions))
    except Exception as e:
        await app.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Ошибка при проверке директа: {e}")

    _save_seen(seen)


async def _poll_loop(app: Application) -> None:
    # Give the bot a moment to fully start before the first check.
    await asyncio.sleep(10)
    while True:
        try:
            await _poll_once(app)
            await _poll_pending_posts(app)
        except Exception as e:
            try:
                await app.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Ошибка фоновой проверки: {e}")
            except Exception:
                pass
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def _post_init(app: Application) -> None:
    app.create_task(_poll_loop(app))
    app.create_task(_luna_ideas_loop(app))
    app.create_task(_luna_autogen_loop(app))
    app.create_task(_followers_loop(app))
    app.create_task(_jarvis_supervise(app))  # Jarvis takes over ig-agent run automatically


# ───────────────────── FAQ auto-replies (bounded automation) ─────────────────────
# Only pre-approved Q&A pairs get sent automatically, and only in reply to
# people who message/comment first (never unsolicited). Anything that
# doesn't clearly match an approved FAQ still goes through the normal
# human-in-the-loop suggestion flow — this never expands into cold outreach.

def _load_faq() -> list[dict]:
    if FAQ_FILE.exists():
        try:
            return json.loads(FAQ_FILE.read_text())
        except Exception:
            pass
    return []


def _save_faq(items: list[dict]) -> None:
    FAQ_FILE.parent.mkdir(parents=True, exist_ok=True)
    FAQ_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2))


async def _match_faq(incoming_text: str) -> str | None:
    """Return a pre-approved answer if the incoming message clearly matches
    one of the approved FAQ questions, else None."""
    faqs = _load_faq()
    if not faqs:
        return None
    from instagram_ai_agent.core.llm import generate_json

    faq_list = "\n".join(f"{i}. {f['question']}" for i, f in enumerate(faqs))
    prompt = (
        f"Входящее сообщение: \"{incoming_text}\"\n\n"
        f"Список одобренных частых вопросов:\n{faq_list}\n\n"
        "Если входящее сообщение явно про то же самое, что один из вопросов из списка — "
        'верни {"match": номер}. Если нет явного совпадения — {"match": -1}. '
        "Совпадение должно быть уверенным, при малейшем сомнении — -1."
    )
    try:
        result = await generate_json("caption", prompt, expect="object", max_tokens=50, temperature=0.0)
        idx = result.get("match", -1) if isinstance(result, dict) else -1
        if isinstance(idx, int) and 0 <= idx < len(faqs):
            return faqs[idx]["answer"]
    except Exception:
        pass
    return None


@_only_allowed
async def cmd_faq_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    faqs = _load_faq()
    if not faqs:
        await update.message.reply_text(
            "Список пуст. Добавьте вопрос: /faq_add Вопрос | Ответ"
        )
        return
    lines = [f"{i+1}. {f['question']} → {f['answer']}" for i, f in enumerate(faqs)]
    await update.message.reply_text("*Частые вопросы (авто-ответ):*\n\n" + "\n".join(lines), parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_faq_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = " ".join(context.args)
    if "|" not in raw:
        await update.message.reply_text("Формат: /faq_add Вопрос | Готовый ответ")
        return
    question, answer = raw.split("|", 1)
    faqs = _load_faq()
    faqs.append({"question": question.strip(), "answer": answer.strip()})
    _save_faq(faqs)
    await update.message.reply_text(f"✅ Добавлено в FAQ ({len(faqs)} всего).")


@_only_allowed
async def cmd_faq_remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /faq_remove НОМЕР (посмотреть номера — /faq_list)")
        return
    idx = int(context.args[0]) - 1
    faqs = _load_faq()
    if 0 <= idx < len(faqs):
        removed = faqs.pop(idx)
        _save_faq(faqs)
        await update.message.reply_text(f"🗑 Удалено: {removed['question']}")
    else:
        await update.message.reply_text("Такого номера нет.")


# ───────────────────── real preview images (Pollinations, free) + optional video (Replicate) ─────────────────────

def _pollinations_generate_image(prompt: str, seed: int | None = None) -> Path:
    import requests
    import urllib.parse

    encoded = urllib.parse.quote(prompt)
    url = f"{POLLINATIONS_BASE}{encoded}?width=1024&height=1024&nologo=true"
    if seed is not None:
        url += f"&seed={seed}"
    resp = requests.get(url, timeout=60)
    resp.raise_for_status()
    IDEAS_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    dest = IDEAS_MEDIA_DIR / f"{uuid.uuid4().hex[:12]}.jpg"
    dest.write_bytes(resp.content)
    return dest


def _replicate_enabled() -> bool:
    if not REPLICATE_API_TOKEN:
        return False
    if REPLICATE_SETTINGS_FILE.exists():
        try:
            return json.loads(REPLICATE_SETTINGS_FILE.read_text()).get("enabled", True)
        except Exception:
            pass
    return True


def _set_replicate_enabled(value: bool) -> None:
    REPLICATE_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPLICATE_SETTINGS_FILE.write_text(json.dumps({"enabled": value}))


def _replicate_generate_video(image_path: Path, prompt: str) -> Path:
    import replicate

    client = replicate.Client(api_token=REPLICATE_API_TOKEN)
    with open(image_path, "rb") as f:
        output = client.run(REPLICATE_VIDEO_MODEL, input={"image": f, "prompt": prompt})
    # Replicate returns either a URL string, a list of URLs, or a FileOutput-like object.
    url = output[0] if isinstance(output, list) else output
    url = str(url)
    import requests

    resp = requests.get(url, timeout=180)
    resp.raise_for_status()
    dest = IDEAS_MEDIA_DIR / f"{uuid.uuid4().hex[:12]}.mp4"
    dest.write_bytes(resp.content)
    return dest


async def _generate_idea_concepts(count: int = 3) -> list[dict]:
    """SMM-specialist step: invent `count` genuinely different post concepts
    for the niche. Each gets a real preview image next."""
    from instagram_ai_agent.core.llm import generate_json
    from instagram_ai_agent.core.config import load_niche

    cfg = load_niche()
    prompt = (
        f"Ниша: {cfg.niche}. Аудитория: {cfg.target_audience}.\n"
        f"Придумай {count} РАЗНЫХ концепции поста на сегодня — разные ракурсы, не повторяющиеся. "
        'Верни JSON-массив объектов: [{"topic": "...", "hook": "...", "caption": "...", '
        '"image_prompt": "детальное описание картинки на английском для генератора изображений"}]'
    )
    result = await generate_json("caption", prompt, expect="array", max_tokens=1200, temperature=0.9)
    return result if isinstance(result, list) else []


def _idea_keyboard(idea_id: str) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton("🖼 Только фото", callback_data=f"idea_photo:{idea_id}"),
        InlineKeyboardButton("🎬 Сделать видео", callback_data=f"idea_video:{idea_id}"),
    ]]
    return InlineKeyboardMarkup(rows)


async def _send_ideas_with_previews(app_or_message, count: int = 3, is_query: bool = False) -> None:
    concepts = await _generate_idea_concepts(count)
    if not concepts:
        text = "Не получилось придумать идеи, попробуйте ещё раз чуть позже."
        if is_query:
            await app_or_message.reply_text(text)
        else:
            await app_or_message.bot.send_message(ALLOWED_CHAT_ID, text)
        return

    for concept in concepts:
        idea_id = uuid.uuid4().hex[:10]
        try:
            img_path = await asyncio.to_thread(_pollinations_generate_image, concept.get("image_prompt", concept.get("topic", "")))
        except Exception as e:
            img_path = None
            img_error = str(e)
        else:
            img_error = None

        IDEA_PENDING[idea_id] = {
            "topic": concept.get("topic", ""),
            "hook": concept.get("hook", ""),
            "caption": concept.get("caption", ""),
            "image_prompt": concept.get("image_prompt", ""),
            "image_path": str(img_path) if img_path else None,
        }
        caption_text = f"🎨 {concept.get('topic','')}\n\n🪝 {concept.get('hook','')}\n\n{concept.get('caption','')}"
        kb = _idea_keyboard(idea_id)
        if img_path and img_path.exists():
            if is_query:
                await app_or_message.reply_photo(photo=img_path.open("rb"), caption=caption_text[:1024], reply_markup=kb)
            else:
                await app_or_message.bot.send_photo(ALLOWED_CHAT_ID, photo=img_path.open("rb"), caption=caption_text[:1024], reply_markup=kb)
        else:
            note = caption_text + f"\n\n⚠️ Картинку сгенерировать не получилось: {img_error}"
            if is_query:
                await app_or_message.reply_text(note, reply_markup=kb)
            else:
                await app_or_message.bot.send_message(ALLOWED_CHAT_ID, note, reply_markup=kb)


async def _finalize_idea_as_post(idea_id: str, *, as_video: bool) -> str:
    """Take a picked idea (photo or video) and enqueue it into the normal
    content_queue → same review/approve/publish flow as everything else."""
    from instagram_ai_agent.core import db
    from instagram_ai_agent.content import dedup
    from instagram_ai_agent.content import hashtags as hashtags_mod
    from instagram_ai_agent.core.config import load_niche

    idea = IDEA_PENDING.get(idea_id)
    if not idea or not idea.get("image_path"):
        return "❌ Идея не найдена или картинка не была сгенерирована."

    media_path = Path(idea["image_path"])
    fmt = "photo"

    if as_video:
        if not _replicate_enabled():
            return "⏸ Видео-генерация выключена или REPLICATE_API_TOKEN не задан. Используйте /replicate on."
        try:
            video_path = await asyncio.to_thread(
                _replicate_generate_video, media_path, idea.get("image_prompt", idea.get("hook", ""))
            )
            media_path = video_path
            fmt = "reel_ai"
        except Exception as e:
            return f"❌ Не получилось сгенерировать видео: {e}"

    cfg = load_niche()
    phash = dedup.compute_phash(Path(idea["image_path"]))  # always hash the still image
    tags = hashtags_mod.build_hashtags(cfg)
    full_caption = (idea["caption"].strip() + "\n\n" + hashtags_mod.format_hashtags(tags)).strip()
    cid = db.content_enqueue(
        format=fmt,
        caption=full_caption,
        hashtags=tags,
        media_paths=[str(media_path.resolve())],
        phash=phash,
        critic_score=None,
        critic_notes="luna_smm_idea",
        generator="luna",
        status="pending_review",
    )
    IDEA_PENDING.pop(idea_id, None)
    return f"✅ Добавлено в очередь на проверку (id={cid})."


async def _luna_ideas_loop(app: Application) -> None:
    """Every ~2.5h, the SMM specialist invents fresh post concepts with real
    preview images and sends them with 🖼/🎬 pick buttons."""
    await asyncio.sleep(300)  # let the bot settle first
    while True:
        try:
            await app.bot.send_message(ALLOWED_CHAT_ID, "🎨 Луна придумывает идеи на сегодня…")
            await _send_ideas_with_previews(app, count=2)
        except Exception as e:
            await app.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Ошибка генерации идей: {e}")
        await asyncio.sleep(IDEAS_INTERVAL_SECONDS)


async def _check_followers(app: Application) -> None:
    """Reactive monitoring only: reads your own follower list and reports
    who followed/unfollowed since last check. Never touches other accounts."""
    cl = await _get_ig_client()
    own_id = str(getattr(cl.cl, "user_id", "") or "")
    if not own_id:
        return

    followers = await asyncio.to_thread(cl.cl.user_followers, own_id)
    current = {str(pk): getattr(u, "username", str(pk)) for pk, u in followers.items()}

    if FOLLOWERS_FILE.exists():
        try:
            previous: dict = json.loads(FOLLOWERS_FILE.read_text())
        except Exception:
            previous = {}
    else:
        previous = {}

    if previous:  # skip notifying on the very first run (no baseline yet)
        new_followers = [uname for pk, uname in current.items() if pk not in previous]
        unfollowed = [uname for pk, uname in previous.items() if pk not in current]
        for uname in new_followers:
            await app.bot.send_message(ALLOWED_CHAT_ID, f"➕ Новый подписчик: @{uname}")
        for uname in unfollowed:
            await app.bot.send_message(ALLOWED_CHAT_ID, f"➖ Отписался: @{uname}")

    FOLLOWERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    FOLLOWERS_FILE.write_text(json.dumps(current))


async def _followers_loop(app: Application) -> None:
    await asyncio.sleep(60)
    while True:
        try:
            await _check_followers(app)
        except Exception as e:
            await app.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Ошибка проверки подписчиков: {e}")
        await asyncio.sleep(FOLLOWERS_CHECK_INTERVAL_SECONDS)


async def _luna_autogen_loop(app: Application) -> None:
    """Keep a small backlog of ready-to-review posts warm in the background,
    so 'кинь мне готовые посты' always has something fresh to show."""
    await asyncio.sleep(600)
    while True:
        try:
            pending = _query_pending_posts(limit=1)
            approved = _query_approved_posts(limit=1)
            if not pending and not approved:
                await run_ig_agent("generate", "--count", "3", timeout=900)
                await _poll_pending_posts(app)
        except Exception as e:
            await app.bot.send_message(ALLOWED_CHAT_ID, f"⚠️ Ошибка автоподготовки постов: {e}")
        await asyncio.sleep(6 * 3600)  # check every 6h, only tops up if empty


# ───────────────────── sending the chosen reply ─────────────────────

async def _send_comment_reply(pending: dict, text: str) -> str:
    cl = await _get_ig_client()
    from instagram_ai_agent.core import db

    try:
        await asyncio.to_thread(
            cl.cl.media_comment,
            pending["media_pk"], text, replied_to_comment_id=pending["comment_pk"],
        )
    except TypeError:
        # older instagrapi without replied_to_comment_id support
        await asyncio.to_thread(cl.cl.media_comment, pending["media_pk"], text)
    db.inbound_comment_mark_replied(pending["comment_pk"], "")
    return "✅ Ответ на комментарий отправлен."


async def _send_dm_reply(pending: dict, text: str) -> str:
    cl = await _get_ig_client()
    await asyncio.to_thread(cl.send_dm, pending["recipient_id"], text)
    return "✅ Сообщение в директ отправлено."


async def _approve_and_post(post_id: int) -> str:
    """Mark approved, then post it right now via the CLI (reuses all the
    existing warmup/backoff/error-handling logic instead of duplicating it)."""
    from instagram_ai_agent.core import db

    db.content_update_status(post_id, "approved")
    result = await run_ig_agent("drain", timeout=300)
    return result


async def _update_post_caption(post_id: int, new_caption: str) -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE content_queue SET caption = ? WHERE id = ?", (new_caption, post_id))
    conn.commit()
    conn.close()


async def _reject_post(post_id: int) -> None:
    from instagram_ai_agent.core import db

    db.content_update_status(post_id, "rejected")


def _query_approved_posts(limit: int = 10) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT id, format, caption, media_paths, scheduled_for, created_at
        FROM content_queue
        WHERE status = 'approved'
        ORDER BY created_at ASC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def _approved_post_keyboard(post_id: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("📤 Опубликовать сейчас", callback_data=f"postnow:{post_id}")]]
    return InlineKeyboardMarkup(rows)


async def _send_approved_posts(app_or_msg, is_query: bool = False) -> None:
    rows = _query_approved_posts()
    if not rows:
        text = "Нет одобренных постов, ожидающих публикации."
        if is_query:
            await app_or_msg.reply_text(text)
        else:
            await app_or_msg.bot.send_message(ALLOWED_CHAT_ID, text)
        return
    send = app_or_msg.reply_text if is_query else (lambda *a, **k: app_or_msg.bot.send_message(ALLOWED_CHAT_ID, *a, **k))
    for row in rows:
        media_paths = json.loads(row["media_paths"] or "[]")
        when = row.get("scheduled_for") or "не запланировано"
        text = f"📋 ({row['format']}) — публикация: {when}\n\n{row['caption']}"
        kb = _approved_post_keyboard(row["id"])
        sent = False
        if media_paths:
            first = Path(media_paths[0])
            if first.exists():
                try:
                    if is_query:
                        chat = app_or_msg.chat
                    else:
                        chat = None
                    if first.suffix.lower() in (".mp4", ".mov"):
                        if is_query:
                            await app_or_msg.reply_video(video=first.open("rb"), caption=text, reply_markup=kb)
                        else:
                            await app_or_msg.bot.send_video(ALLOWED_CHAT_ID, video=first.open("rb"), caption=text, reply_markup=kb)
                    else:
                        if is_query:
                            await app_or_msg.reply_photo(photo=first.open("rb"), caption=text, reply_markup=kb)
                        else:
                            await app_or_msg.bot.send_photo(ALLOWED_CHAT_ID, photo=first.open("rb"), caption=text, reply_markup=kb)
                    sent = True
                except Exception:
                    sent = False
        if not sent:
            if is_query:
                await app_or_msg.reply_text(text, reply_markup=kb)
            else:
                await app_or_msg.bot.send_message(ALLOWED_CHAT_ID, text, reply_markup=kb)


async def _post_now(post_id: int) -> str:
    """Publish a specific approved post immediately, out of its normal schedule slot."""
    from instagram_ai_agent.core import db

    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE content_queue SET scheduled_for = ? WHERE id = ?",
        (__import__("datetime").datetime.now(__import__("datetime").UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), post_id),
    )
    conn.commit()
    conn.close()
    result = await run_ig_agent("drain", timeout=300)
    return result


def _pinterest_headers() -> dict:
    return {"Authorization": f"Bearer {PINTEREST_TOKEN}"}


def _pinterest_find_board_id(board_name: str) -> str | None:
    import requests

    resp = requests.get(
        "https://api.pinterest.com/v5/boards",
        headers=_pinterest_headers(),
        params={"page_size": 100},
        timeout=20,
    )
    resp.raise_for_status()
    for board in resp.json().get("items", []):
        if board.get("name", "").strip().lower() == board_name.strip().lower():
            return board["id"]
    return None


def _pinterest_fetch_pins(board_id: str, limit: int = 5) -> list[dict]:
    import requests

    resp = requests.get(
        f"https://api.pinterest.com/v5/boards/{board_id}/pins",
        headers=_pinterest_headers(),
        params={"page_size": limit},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("items", [])


def _pinterest_download_image(pin: dict) -> Path | None:
    import requests

    images = pin.get("media", {}).get("images", {})
    # Pinterest returns several sizes; grab the largest available.
    best_url = None
    best_area = 0
    for size in images.values():
        url = size.get("url")
        area = size.get("width", 0) * size.get("height", 0)
        if url and area > best_area:
            best_url, best_area = url, area
    if not best_url:
        return None
    PINTEREST_DL_DIR.mkdir(parents=True, exist_ok=True)
    dest = PINTEREST_DL_DIR / f"{pin['id']}.jpg"
    if dest.exists():
        return dest
    resp = requests.get(best_url, timeout=30)
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest


async def _pinterest_import(board_name: str, limit: int = 5) -> list[dict]:
    """Fetch recent pins from one of YOUR OWN Pinterest boards, download the
    images, write an AI-drafted caption, and enqueue each as pending_review —
    same review flow as generated posts. Never touches other people's boards."""
    from instagram_ai_agent.core import db
    from instagram_ai_agent.core.config import load_niche
    from instagram_ai_agent.content import dedup
    from instagram_ai_agent.content import hashtags as hashtags_mod
    from instagram_ai_agent.core.llm import generate

    if not PINTEREST_TOKEN:
        raise RuntimeError("PINTEREST_ACCESS_TOKEN не задан в .env")

    board_id = await asyncio.to_thread(_pinterest_find_board_id, board_name)
    if not board_id:
        raise RuntimeError(f"Доска «{board_name}» не найдена среди ваших досок Pinterest")

    pins = await asyncio.to_thread(_pinterest_fetch_pins, board_id, limit)
    cfg = load_niche()
    created = []
    for pin in pins:
        img_path = await asyncio.to_thread(_pinterest_download_image, pin)
        if not img_path:
            continue
        title = pin.get("title") or pin.get("description") or ""
        prompt = (
            f"Вот пин с Pinterest под названием/описанием: \"{title}\". "
            "Напиши короткую подпись для этого фото в Instagram для странички про личные "
            "финансы. 1-2 предложения, живо, без канцелярита."
        )
        caption_body = await generate("caption", prompt, max_tokens=200, temperature=0.9)
        phash = dedup.compute_phash(img_path)
        tags = hashtags_mod.build_hashtags(cfg)
        full_caption = (caption_body.strip() + "\n\n" + hashtags_mod.format_hashtags(tags)).strip()
        cid = db.content_enqueue(
            format="photo",
            caption=full_caption,
            hashtags=tags,
            media_paths=[str(img_path.resolve())],
            phash=phash,
            critic_score=None,
            critic_notes="pinterest_import",
            generator="pinterest",
            status="pending_review",
        )
        created.append({"id": cid, "caption": full_caption, "media_paths": [str(img_path)]})
    return created


# ───────────────────── Luna: natural-language command routing ─────────────────────

_LUNA_ACTIONS = (
    "generate",   # params: {"count": int}
    "ideas",      # params: {"count": int} — SMM concepts with real preview images
    "drain",
    "status",
    "pause",
    "resume",
    "doctor",
    "warmup",
    "comments",
    "queue",
    "pinterest",  # params: {"board": str, "count": int}
    "chat",       # not an action — just talk / give advice
)


async def _luna_classify(text: str) -> dict:
    from instagram_ai_agent.core.llm import generate_json

    prompt = (
        f'Владелец аккаунта написал: "{text}"\n\n'
        f"Определи, какое действие он просит выполнить, из списка: {', '.join(_LUNA_ACTIONS)}.\n"
        'Если это не просьба о конкретном действии (просто разговор, вопрос, совет) — action="chat".\n'
        'Для "generate" достань count (по умолчанию 3). Для "pinterest" достань board (название доски) и count (по умолчанию 5).\n'
        'Верни JSON: {"action": "...", "count": 3, "board": ""}'
    )
    try:
        result = await generate_json("caption", prompt, expect="object", max_tokens=200, temperature=0.2)
        if isinstance(result, dict) and result.get("action") in _LUNA_ACTIONS:
            return result
    except Exception:
        pass
    return {"action": "chat"}


def _load_luna_history() -> list[dict]:
    if LUNA_HISTORY_FILE.exists():
        try:
            return json.loads(LUNA_HISTORY_FILE.read_text())
        except Exception:
            pass
    return []


def _save_luna_history(history: list[dict]) -> None:
    LUNA_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    history = history[-LUNA_HISTORY_LIMIT:]
    LUNA_HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False))


async def _luna_chat_reply(text: str) -> str:
    """Persisted to disk (not context.user_data) so Луна remembers past
    conversations even across bot restarts."""
    from instagram_ai_agent.core.llm import generate

    history = _load_luna_history()
    transcript = "\n".join(
        f"{'Владелец' if turn['role'] == 'user' else 'Луна'}: {turn['content']}" for turn in history
    )
    prompt = (
        f"{transcript}\n\nВладелец: {text}\nЛуна:" if transcript else text
    )
    reply = await generate("caption", prompt, system=LUNA_SYSTEM, max_tokens=400, temperature=0.8)

    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    _save_luna_history(history)
    return reply


async def _luna_handle(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    decision = await _luna_classify(text)
    action = decision.get("action", "chat")

    if action == "chat":
        reply = await _luna_chat_reply(text)
        await update.message.reply_text(reply)
        return

    await update.message.reply_text(f"🌙 Луна: поняла, делаю — {action}…")

    if action == "generate":
        count = str(decision.get("count") or 3)
        result = await run_ig_agent("generate", "--count", count, timeout=900)
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
        await _poll_pending_posts(context.application)
    elif action == "ideas":
        count = int(decision.get("count") or 3)
        await _send_ideas_with_previews(update.message, count=count, is_query=True)
    elif action == "drain":
        result = await run_ig_agent("drain")
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    elif action == "status":
        result = await run_ig_agent("status")
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    elif action == "pause":
        result = await run_ig_agent("pause")
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    elif action == "resume":
        result = await run_ig_agent("resume")
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    elif action == "doctor":
        result = await run_ig_agent("doctor")
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    elif action == "warmup":
        result = await run_ig_agent("warmup-status")
        await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    elif action == "comments":
        rows = _query_recent_comments()
        await update.message.reply_text(format_comments_report(rows), parse_mode=ParseMode.MARKDOWN)
    elif action == "queue":
        await _send_approved_posts(update.message, is_query=True)
    elif action == "pinterest":
        board = decision.get("board") or ""
        count = int(decision.get("count") or 5)
        if not board:
            await update.message.reply_text("🌙 Луна: с какой доски Pinterest брать фото? Напиши название.")
            return
        try:
            created = await _pinterest_import(board, limit=count)
        except Exception as e:
            await update.message.reply_text(f"🌙 Луна: не получилось — {e}")
            return
        await update.message.reply_text(f"🌙 Луна: добавила {len(created)} пост(ов), отправляю на проверку.")
        await _poll_pending_posts(context.application)


# ───────────────────── Jarvis: supervises `ig-agent run`, self-heals known issues ─────────────────────

_JARVIS_STATE = {
    "proc": None,       # asyncio.subprocess.Process
    "task": None,       # asyncio.Task running the supervise loop
    "restarts": 0,
    "running": False,
}
_JARVIS_MAX_RESTARTS = 3  # crash-loop guard


def _resolve_merge_conflicts_keep_head(path: Path) -> bool:
    """Same fix we did by hand all day: drop everything between ======= and
    >>>>>>> , keep the HEAD side, strip the marker lines. Returns True if the
    file actually contained conflict markers."""
    text = path.read_text()
    if "<<<<<<<" not in text:
        return False
    lines = text.splitlines(keepends=True)
    result: list[str] = []
    skip_mode = None
    for line in lines:
        if line.startswith("<<<<<<<"):
            skip_mode = "ours"
            continue
        if line.startswith("======="):
            skip_mode = "theirs"
            continue
        if line.startswith(">>>>>>>"):
            skip_mode = None
            continue
        if skip_mode == "theirs":
            continue
        result.append(line)
    path.write_text("".join(result))
    return True


async def _jarvis_try_autofix(recent_lines: list[str]) -> str | None:
    """Look at the last chunk of log output for a known, safe-to-fix pattern.
    Returns a human-readable description of what was fixed, or None if
    nothing matched (caller should then just report to the user)."""
    import re
    import subprocess

    blob = "\n".join(recent_lines)

    m = re.search(r"ModuleNotFoundError: No module named '([\w\.]+)'", blob)
    if m:
        pkg = m.group(1).split(".")[0]
        proc = subprocess.run(
            [str(PROJECT_ROOT / ".venv" / "bin" / "pip"), "install", pkg],
            capture_output=True, text=True, timeout=180,
        )
        if proc.returncode == 0:
            return f"Не хватало пакета `{pkg}` — установил его и перезапускаю."
        return None

    m = re.search(r'File "([^"]+\.py)", line \d+\s*\n?\s*(?:>{3,}|<{3,}|={3,})', blob)
    file_path = None
    for fm in re.finditer(r'File "([^"]+\.py)", line \d+', blob):
        file_path = fm.group(1)  # keep the LAST "File ..." frame before the SyntaxError
    if file_path and ("SyntaxError" in blob or "invalid decimal literal" in blob):
        p = Path(file_path)
        if p.exists():
            try:
                fixed = _resolve_merge_conflicts_keep_head(p)
            except Exception:
                fixed = False
            if fixed:
                return f"В файле `{p.name}` остались маркеры git-конфликта — убрал их и перезапускаю."

    return None


async def _jarvis_supervise(app: Application) -> None:
    state = _JARVIS_STATE
    state["running"] = True
    state["restarts"] = 0
    ig_agent_bin = str(IG_AGENT_BIN)

    while state["running"]:
        await app.bot.send_message(ALLOWED_CHAT_ID, "🤖 Джарвис: запускаю ig-agent run…")
        proc = await asyncio.create_subprocess_exec(
            ig_agent_bin, "run",
            cwd=PROJECT_ROOT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        state["proc"] = proc

        buffer: list[str] = []
        crashed_with_error = False

        assert proc.stdout is not None
        while True:
            line_bytes = await proc.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode(errors="replace").rstrip("\n")
            buffer.append(line)
            buffer = buffer[-60:]  # keep a rolling window, tracebacks aren't infinite

            if "Traceback (most recent call last)" in line or "SyntaxError" in line or "ModuleNotFoundError" in line:
                crashed_with_error = True

        await proc.wait()
        state["proc"] = None

        if not state["running"]:
            # stopped intentionally via /jarvis_stop
            await app.bot.send_message(ALLOWED_CHAT_ID, "🤖 Джарвис: остановлен по команде.")
            return

        if not crashed_with_error and proc.returncode == 0:
            await app.bot.send_message(ALLOWED_CHAT_ID, "🤖 Джарвис: процесс завершился штатно.")
            return

        # Something went wrong — try to auto-fix from the tail of the log.
        fix_desc = await _jarvis_try_autofix(buffer)
        if fix_desc:
            state["restarts"] += 1
            if state["restarts"] > _JARVIS_MAX_RESTARTS:
                await app.bot.send_message(
                    ALLOWED_CHAT_ID,
                    "🤖 Джарвис: похоже, зациклился на попытках починить — останавливаюсь, "
                    "чтобы не сделать хуже. Посмотри лог сам, я жду команд.",
                )
                state["running"] = False
                return
            await app.bot.send_message(ALLOWED_CHAT_ID, f"🤖 Джарвис: {fix_desc}")
            await asyncio.sleep(3)
            continue  # loop → restart ig-agent run

        # Unknown problem — report and stop (no crash-looping on the unknown).
        tail = "\n".join(buffer[-25:])
        if len(tail) > 3000:
            tail = tail[-3000:]
        await app.bot.send_message(
            ALLOWED_CHAT_ID,
            f"🤖 Джарвис: ig-agent run упал, и я не знаю, как это починить сам. "
            f"Вот последние строки лога:\n```\n{tail}\n```\n\n"
            "Напиши мне, что делать, или почини вручную и запусти /jarvis_start заново.",
            parse_mode=ParseMode.MARKDOWN,
        )
        state["running"] = False
        return


# ───────────────────── command handlers ─────────────────────

def main_menu() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📝 Сгенерировать 3", callback_data="generate:3"),
            InlineKeyboardButton("📤 Опубликовать", callback_data="drain"),
        ],
        [
            InlineKeyboardButton("📊 Статус", callback_data="status"),
            InlineKeyboardButton("🩺 Диагностика", callback_data="doctor"),
        ],
        [
            InlineKeyboardButton("⏸ Пауза", callback_data="pause"),
            InlineKeyboardButton("▶️ Продолжить", callback_data="resume"),
        ],
        [
            InlineKeyboardButton("🔥 Статус разогрева", callback_data="warmup-status"),
        ],
        [
            InlineKeyboardButton("💬 Комментарии", callback_data="comments"),
            InlineKeyboardButton("📋 Одобренные посты", callback_data="approved_list"),
        ],
    ]
    return InlineKeyboardMarkup(rows)


@_only_allowed
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🌙 Я Луна — просто пиши мне обычными словами, что нужно сделать "
        "(«сделай 3 поста», «что там с публикациями», «возьми фото с доски ...»). "
        "Раз в 2-3 часа буду сама присылать идеи по нише, и держу в запасе готовые посты.\n\n"
        "🤖 Джарвис уже взял на себя ig-agent run и следит за ошибками сам. "
        "Обратитесь «Джарвис, ...» с любым вопросом, или /jarvis_status.\n\n"
        "💬 Частые вопросы отвечаются автоматически, если добавлены через /faq_add. "
        "Всё остальное — с вашим подтверждением через кнопки.\n\n"
        "Или выберите действие ниже:",
        reply_markup=main_menu(),
    )


@_only_allowed
async def cmd_generate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    count = context.args[0] if context.args else "3"
    await update.message.reply_text(f"Генерирую {count} пост(ов)… это может занять пару минут.")
    result = await run_ig_agent("generate", "--count", str(count), timeout=900)
    await update.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
    await _poll_pending_posts(context.application)


@_only_allowed
async def cmd_drain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Публикую одобренные посты…")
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


@_only_allowed
async def cmd_comments(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = _query_recent_comments()
    await update.message.reply_text(format_comments_report(rows), parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def cmd_jarvis_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _JARVIS_STATE["running"]:
        await update.message.reply_text("🤖 Джарвис уже работает.")
        return
    context.application.create_task(_jarvis_supervise(context.application))
    await update.message.reply_text("🤖 Джарвис: беру на себя ig-agent run.")


@_only_allowed
async def cmd_jarvis_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _JARVIS_STATE["running"]:
        await update.message.reply_text("🤖 Джарвис не запущен.")
        return
    _JARVIS_STATE["running"] = False
    proc = _JARVIS_STATE["proc"]
    if proc:
        proc.terminate()
    await update.message.reply_text("🤖 Джарвис: останавливаюсь…")


async def _jarvis_chat_reply(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Jarvis only speaks up on its own when it fixed something or gave up.
    When directly addressed, it answers using whatever it currently knows
    about the system's health."""
    from instagram_ai_agent.core.llm import generate

    state = _JARVIS_STATE
    status_line = (
        f"Процесс ig-agent run: {'работает' if state['running'] else 'остановлен'}. "
        f"Перезапусков из-за ошибок: {state['restarts']}."
    )
    prompt = f"{status_line}\n\nВопрос от владельца: \"{text}\""
    try:
        reply = await generate("caption", prompt, system=JARVIS_SYSTEM, max_tokens=350, temperature=0.5)
    except Exception as e:
        reply = f"Не могу сейчас проверить ({e}), но вот что знаю: {status_line}"
    await update.message.reply_text(reply)


@_only_allowed
async def cmd_luna_forget(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _save_luna_history([])
    await update.message.reply_text("🌙 Луна: память очищена, начинаем с чистого листа.")


@_only_allowed
async def cmd_jarvis_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if _JARVIS_STATE["running"]:
        await update.message.reply_text(
            f"🤖 Джарвис работает. Перезапусков из-за ошибок: {_JARVIS_STATE['restarts']}."
        )
    else:
        await update.message.reply_text("🤖 Джарвис не запущен. Наберите /jarvis_start.")


@_only_allowed
async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _send_approved_posts(update.message, is_query=True)


@_only_allowed
async def cmd_ideas(update: Update, context: ContextTypes.DEFAULT_TYPE):
    count = int(context.args[0]) if context.args and context.args[0].isdigit() else 3
    await update.message.reply_text("🎨 Луна придумывает идеи с картинками, подождите примерно минуту…")
    await _send_ideas_with_previews(update.message, count=count, is_query=True)


@_only_allowed
async def cmd_replicate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = (context.args[0].lower() if context.args else "").strip()
    if arg in ("on", "вкл", "1", "true"):
        if not REPLICATE_API_TOKEN:
            await update.message.reply_text("⚠️ REPLICATE_API_TOKEN не задан в .env — сначала добавьте ключ.")
            return
        _set_replicate_enabled(True)
        await update.message.reply_text("✅ Генерация видео включена.")
    elif arg in ("off", "выкл", "0", "false"):
        _set_replicate_enabled(False)
        await update.message.reply_text("⏸ Генерация видео выключена — кнопка «Сделать видео» будет присылать фото вместо этого.")
    else:
        state = "включена ✅" if _replicate_enabled() else "выключена ⏸"
        await update.message.reply_text(f"Генерация видео сейчас {state}.\nИспользование: /replicate on или /replicate off.")


@_only_allowed
async def cmd_pinterest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Использование: /pinterest Название доски [количество]")
        return
    *name_parts, maybe_limit = context.args
    if maybe_limit.isdigit():
        board_name = " ".join(name_parts)
        limit = int(maybe_limit)
    else:
        board_name = " ".join(context.args)
        limit = 5
    await update.message.reply_text(f"Загружаю до {limit} пинов с доски «{board_name}»…")
    try:
        created = await _pinterest_import(board_name, limit=limit)
    except Exception as e:
        await update.message.reply_text(f"❌ Ошибка: {e}")
        return
    if not created:
        await update.message.reply_text("Не нашлось новых пинов с картинками на этой доске.")
        return
    await update.message.reply_text(f"Готово, добавлено {len(created)} пост(ов). Отправляю на проверку…")
    await _poll_pending_posts(context.application)


@_only_allowed
async def cmd_checknow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Проверяю комментарии, директ и подписчиков прямо сейчас…")
    errors = []
    try:
        await _poll_once(context.application)
    except Exception as e:
        errors.append(f"комментарии/директ: {e}")
    try:
        await _check_followers(context.application)
    except Exception as e:
        errors.append(f"подписчики: {e}")
    if errors:
        await update.message.reply_text("⚠️ Ошибки:\n" + "\n".join(errors))
    else:
        await update.message.reply_text("Готово.")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query.message.chat_id != ALLOWED_CHAT_ID:
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    data = query.data

    # ---- idea preview pick buttons ----
    if data.startswith("idea_photo:") or data.startswith("idea_video:"):
        as_video = data.startswith("idea_video:")
        idea_id = data.split(":", 1)[1]
        await query.message.reply_text("🎬 Генерирую видео…" if as_video else "📤 Добавляю в очередь…")
        result = await _finalize_idea_as_post(idea_id, as_video=as_video)
        await query.message.reply_text(result)
        return

    # ---- approved-posts list ----
    if data == "approved_list":
        await _send_approved_posts(context.application)
        return
    if data.startswith("postnow:"):
        pid = int(data.split(":")[1])
        await query.message.reply_text("Публикую…")
        result = await _post_now(pid)
        await query.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
        return

    # ---- post-review buttons ----
    if data.startswith("postok:") or data.startswith("postedit:") or data.startswith("postreject:"):
        action, pid_str = data.split(":")
        pid = int(pid_str)
        if action == "postok":
            await query.message.reply_text("Публикую…")
            result = await _approve_and_post(pid)
            await query.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
        elif action == "postedit":
            context.user_data["awaiting_caption_for"] = pid
            await query.message.reply_text("Пришлите новый текст подписи следующим сообщением:")
        elif action == "postreject":
            await _reject_post(pid)
            await query.message.reply_text("❌ Пост отклонён.")
        return

    # ---- reply-suggestion buttons ----
    if data.startswith("send:") or data.startswith("custom:") or data.startswith("skip:"):
        parts = data.split(":")
        action = parts[0]
        pid = parts[1]
        pending = PENDING.get(pid)
        if not pending:
            await query.message.reply_text("Это предложение уже устарело.")
            return
        if action == "skip":
            PENDING.pop(pid, None)
            await query.message.edit_text(query.message.text + "\n\n(пропущено)")
            return
        if action == "custom":
            context.user_data["awaiting_reply_for"] = pid
            await query.message.reply_text("Напишите текст ответа следующим сообщением:")
            return
        idx = int(parts[2])
        text = pending["suggestions"][idx]
        try:
            if pending["kind"] == "comment":
                result = await _send_comment_reply(pending, text)
            else:
                result = await _send_dm_reply(pending, text)
        except Exception as e:
            result = f"❌ Не удалось отправить: {e}"
        PENDING.pop(pid, None)
        await query.message.edit_text(query.message.text + f"\n\n{result}\nТекст: «{text}»")
        return

    # ---- main menu buttons ----
    if data.startswith("generate"):
        count = data.split(":")[1] if ":" in data else "3"
        await query.message.reply_text(f"Генерирую {count} пост(ов)…")
        result = await run_ig_agent("generate", "--count", count, timeout=900)
        await query.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)
        await _poll_pending_posts(context.application)
        return
    elif data == "drain":
        await query.message.reply_text("Публикую одобренные посты…")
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
    elif data == "comments":
        rows = _query_recent_comments()
        await query.message.reply_text(format_comments_report(rows), parse_mode=ParseMode.MARKDOWN)
        return
    else:
        result = f"Неизвестное действие: {data}"

    await query.message.reply_text(f"```\n{result}\n```", parse_mode=ParseMode.MARKDOWN)


@_only_allowed
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    caption_pid = context.user_data.get("awaiting_caption_for")
    if caption_pid:
        context.user_data["awaiting_caption_for"] = None
        new_caption = update.message.text
        await _update_post_caption(caption_pid, new_caption)
        await update.message.reply_text(
            f"✅ Текст обновлён:\n\n{new_caption}\n\nОдобрить и опубликовать?",
            reply_markup=_post_review_keyboard(caption_pid),
        )
        return

    pid = context.user_data.get("awaiting_reply_for")
    if pid:
        pending = PENDING.get(pid)
        context.user_data["awaiting_reply_for"] = None
        if not pending:
            await update.message.reply_text("Это предложение уже устарело.")
            return
        text = update.message.text
        try:
            if pending["kind"] == "comment":
                result = await _send_comment_reply(pending, text)
            else:
                result = await _send_dm_reply(pending, text)
        except Exception as e:
            result = f"❌ Не удалось отправить: {e}"
        PENDING.pop(pid, None)
        await update.message.reply_text(f"{result}\nТекст: «{text}»")
        return

    # If addressed to Jarvis by name, route there instead of Luna.
    lowered = update.message.text.strip().lower()
    if lowered.startswith("джарвис"):
        await _jarvis_chat_reply(update, context, update.message.text)
        return

    # No special state pending — hand the free-form message to Luna.
    await _luna_handle(update, context, update.message.text)


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).post_init(_post_init).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("generate", cmd_generate))
    app.add_handler(CommandHandler("drain", cmd_drain))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("doctor", cmd_doctor))
    app.add_handler(CommandHandler("warmup", cmd_warmup))
    app.add_handler(CommandHandler("comments", cmd_comments))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("jarvis_start", cmd_jarvis_start))
    app.add_handler(CommandHandler("jarvis_stop", cmd_jarvis_stop))
    app.add_handler(CommandHandler("jarvis_status", cmd_jarvis_status))
    app.add_handler(CommandHandler("luna_forget", cmd_luna_forget))
    app.add_handler(CommandHandler("faq_list", cmd_faq_list))
    app.add_handler(CommandHandler("faq_add", cmd_faq_add))
    app.add_handler(CommandHandler("faq_remove", cmd_faq_remove))
    app.add_handler(CommandHandler("pinterest", cmd_pinterest))
    app.add_handler(CommandHandler("ideas", cmd_ideas))
    app.add_handler(CommandHandler("replicate", cmd_replicate))
    app.add_handler(CommandHandler("checknow", cmd_checknow))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    print("Telegram-бот запущен. Нажмите Ctrl+C, чтобы остановить.")
    app.run_polling()


if __name__ == "__main__":
    main()
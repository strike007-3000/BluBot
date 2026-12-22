"""Mastodon replies through Telegram: alert with a draft, then send, replace, or skip.

Each alert carries the status id and the draft, so any later run can act on the answer.
Public replies left unanswered for MASTODON_REPLY_WAIT_HOURS get the draft automatically.
Private messages and catch-up alerts never do.
"""
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.broadcaster import fetch_mastodon_mentions, fetch_mastodon_status_text, reply_on_mastodon
from src.config import INTERACTION_LIMIT, MASTODON_PENDING_PATH
from src.curator import generate_interactive_reply, get_temporal_context
from src.settings import settings
from src.utils import (
    SafeLogger, load_json_state, load_seen_interactions, save_json_state, save_seen_interactions, smart_truncate
)

DRAFT_MARK = "\n\n✍️ Draft:\n"
FOOTER = "\n\nTap a button, or reply to this message with your own words.\nMastodon reply "
RUN_SLACK_S = 15 * 60  # runs start every 2h give or take; don't miss one by seconds
PENDING_MAX_AGE_S = 24 * 3600
_ALERT_RE = re.compile(re.escape(FOOTER.strip()) + r" (\d+)$")


def _load_pending() -> dict:
    """{status_id: {"draft", "message_id", "author", "alerted_at"}} for drafts that may go out on their own."""
    return load_json_state(MASTODON_PENDING_PATH) if os.path.exists(MASTODON_PENDING_PATH) else {}


def _save_pending(pending: dict) -> None:
    save_json_state(MASTODON_PENDING_PATH, pending)


def is_answer(update: Any) -> bool:
    """True if the update is a tap on, or a text reply to, one of our alerts."""
    query, msg = update.callback_query, update.message
    if query:
        return isinstance(query.data, str) and query.data.startswith("mr:")
    alert = msg.reply_to_message if msg else None
    return bool(alert and isinstance(msg.text, str) and not msg.text.startswith("/")
                and isinstance(alert.text, str) and _ALERT_RE.search(alert.text))


def _format_alert(note: Any, draft: str, auto_hours: float) -> str:
    # The comment is untrusted: it goes first, so the last markers are always ours.
    fate = f"The draft goes out in about {auto_hours:g}h unless you answer." if auto_hours else "Nothing is sent unless you answer."
    kind = "wrote to you privately" if note.private else "wrote"
    text = f"🐘 @{note.author} {kind} on Mastodon:\n{smart_truncate(note.text, 2000)}\n{note.uri}\n\n{fate}"
    return f"{text}{DRAFT_MARK}{draft or '(none)'}{FOOTER}{note.id}"


async def send_alerts(days: int = 1, catchup: bool = False, limit: int = INTERACTION_LIMIT) -> int:
    """Send one Telegram alert per unanswered Mastodon reply; returns how many were sent."""
    from src.telegram_gateway import _make_bot
    seen = load_seen_interactions()
    notes = await fetch_mastodon_mentions(days)
    if catchup:  # normal runs own the last 24h; alerting here too would let them auto-send a skipped draft
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        notes = [n for n in notes if datetime.fromisoformat(n.timestamp) < cutoff]
    else:
        notes = [n for n in notes if n.id not in seen]
    SafeLogger.info(f"Mastodon: {len(notes)} unanswered replies to review.")
    if not notes:
        return 0
    bot, context = _make_bot(settings.telegram_bot_token), get_temporal_context()
    sent = 0
    for note in notes[:limit]:
        draft = ""
        if not note.private:  # private messages stay out of the AI prompt
            post = await fetch_mastodon_status_text(note.root_uri) if note.root_uri else ""
            draft = smart_truncate(await generate_interactive_reply(note.text, note.author, context, post) or "", 400)
        auto_hours = settings.mastodon_reply_wait_hours if draft and not catchup else 0
        buttons = [InlineKeyboardButton("⏭ Skip", callback_data=f"mr:skip:{note.id}")]
        if draft:
            buttons.insert(0, InlineKeyboardButton("✅ Send draft", callback_data=f"mr:send:{note.id}"))
        alert = await bot.send_message(
            chat_id=settings.telegram_user_id, text=_format_alert(note, draft, auto_hours),
            reply_markup=InlineKeyboardMarkup([buttons]), disable_web_page_preview=True,
        )
        sent += 1
        seen.append(note.id)
        save_seen_interactions(seen)
        if auto_hours > 0:
            _save_pending(_load_pending() | {note.id: {
                "draft": draft, "message_id": alert.message_id, "author": note.author, "alerted_at": time.time(),
            }})
    return sent


async def send_overdue_drafts(bot: Any) -> None:
    """Post drafts whose wait is over. Call only after reading the user's answers."""
    pending = _load_pending()
    for status_id, item in list(pending.items()):
        age = time.time() - item["alerted_at"]
        if settings.mastodon_reply_wait_hours > 0 and age < settings.mastodon_reply_wait_hours * 3600 - RUN_SLACK_S:
            continue
        if settings.mastodon_reply_wait_hours > 0 and age < PENDING_MAX_AGE_S + settings.mastodon_reply_wait_hours * 3600:
            try:
                url = await reply_on_mastodon(status_id, item["draft"])
            except Exception as e:  # stays pending; the next run tries again
                SafeLogger.warn(f"Mastodon: automatic reply to {status_id} failed: {type(e).__name__}: {e}")
                continue
            result = f"🤖 No answer from you, so I sent the draft: {url}" if url else "ℹ️ Already answered on Mastodon."
            SafeLogger.info(f"Mastodon: automatic reply to {status_id}: {url or 'already answered'}")
            try:
                await bot.edit_message_text(
                    chat_id=settings.telegram_user_id, message_id=item["message_id"], text=f"🐘 @{item['author']}\n{result}"
                )
            except Exception as e:
                SafeLogger.warn(f"Mastodon: could not update the Telegram alert: {type(e).__name__}")
        del pending[status_id]
        _save_pending(pending)


async def handle_answer(bot: Any, update: Any) -> bool:
    """Act on a tap or text answer to an alert. Returns True if the update was one."""
    if not is_answer(update):
        return False
    query, msg = update.callback_query, update.message
    if query:
        user, alert = query.from_user, query.message
        _, action, status_id = query.data.split(":", 2)
        answer = (alert.text or "").rpartition(DRAFT_MARK)[2].rpartition(FOOTER)[0]
    else:
        user, alert, action, answer = msg.from_user, msg.reply_to_message, "send", msg.text.strip()
        status_id = _ALERT_RE.search(alert.text).group(1)
    if str(user.id) != str(settings.telegram_user_id):
        SafeLogger.warn(f"Telegram: Unauthorized Mastodon answer from user ID: {user.id}")
        return True

    # Telegram repeats updates until they are acknowledged, so act on each one once
    key, seen = f"tg:{update.update_id}", load_seen_interactions()
    if key in seen:
        return True
    save_seen_interactions(seen + [key])
    # Any answer, even one that fails to send, cancels the automatic draft
    pending = _load_pending()
    if pending.pop(status_id, None):
        _save_pending(pending)

    done = True
    if action == "skip":
        result = "⏭ Skipped."
    else:
        try:
            url = await reply_on_mastodon(status_id, answer)
            result = f"✅ Sent: {url}" if url else "ℹ️ Already answered on Mastodon."
        except Exception as e:
            SafeLogger.error(f"Mastodon: answer to {status_id} failed: {type(e).__name__}: {e}")
            done, result = False, f"⚠️ Not sent ({str(e)[:200]}). Answer this message again to retry."
    try:
        if done:  # drops the buttons
            who = (alert.text or "").split("\n", 1)[0]
            await bot.edit_message_text(chat_id=settings.telegram_user_id, message_id=alert.message_id, text=f"{who}\n{result}")
        else:
            await bot.send_message(chat_id=settings.telegram_user_id, text=result, reply_to_message_id=alert.message_id)
    except Exception as e:
        SafeLogger.warn(f"Mastodon: could not update the Telegram alert: {type(e).__name__}")
    return True


async def mastodon_reply_stage() -> None:
    """Post answers given in Telegram, then overdue drafts, then alert about new replies. Never raises."""
    if (settings.is_dry_run or not settings.enable_interactions or not settings.enable_mastodon_comment_replies
            or not (settings.mastodon_token and settings.telegram_bot_token and settings.telegram_user_id)):
        return
    from src.telegram_gateway import _make_bot
    try:
        bot = _make_bot(settings.telegram_bot_token)
        # No offset: updates stay queued for the /topic check that runs next
        updates = await bot.get_updates(limit=100)
        for update in updates:
            await handle_answer(bot, update)
        if len(updates) < 100:  # a full page may hide a later Skip, so leave the drafts for another run
            await send_overdue_drafts(bot)
        await send_alerts()
    except Exception as e:
        SafeLogger.warn(f"Mastodon reply stage failed: {type(e).__name__}: {e}")

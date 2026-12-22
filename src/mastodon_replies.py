"""Hybrid Mastodon replies: BluBot answers a random share, the user answers the rest by hand.

The user's share arrives in Telegram with the message, a draft to copy, and a link to the post.
Private messages and catch-up alerts always go to the user.
"""
import random
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from src.broadcaster import fetch_mastodon_mentions, fetch_mastodon_status_text, reply_on_mastodon
from src.config import INTERACTION_LIMIT
from src.curator import generate_interactive_reply, get_temporal_context
from src.settings import settings
from src.utils import SafeLogger, load_seen_interactions, save_seen_interactions, smart_truncate


async def _draft(note: Any, context: dict) -> str:
    if note.private:  # private messages stay out of the AI prompt
        return ""
    post = await fetch_mastodon_status_text(note.root_uri) if note.root_uri else ""
    # 400 leaves room for the @handle within Mastodon's 500
    return smart_truncate(await generate_interactive_reply(note.text, note.author, context, post) or "", 400)


async def _alert(bot: Any, note: Any, draft: str) -> None:
    kind = "wrote to you privately" if note.private else "wrote"
    text = f"🐘 @{escape(note.author)} {kind} on Mastodon:\n\n{escape(smart_truncate(note.text, 2000))}"
    if draft:  # Telegram copies a <code> block on tap
        text += f"\n\n✍️ Draft (tap to copy):\n<code>{escape(f'@{note.author} {draft}')}</code>"
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("Open on Mastodon", url=note.uri)]]) if note.uri else None
    await bot.send_message(
        chat_id=settings.telegram_user_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True,
    )


async def process_replies(days: int = 1, catchup: bool = False) -> int:
    """Answer or hand over each new reply; returns how many went to Telegram."""
    from src.telegram_gateway import _make_bot
    seen = load_seen_interactions()
    notes = await fetch_mastodon_mentions(days)
    if catchup:  # normal runs own the last 24h; alerting here too would let them answer the same reply
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        notes = [n for n in notes if datetime.fromisoformat(n.timestamp) < cutoff]
    else:
        notes = [n for n in notes if n.id not in seen][:INTERACTION_LIMIT]
    SafeLogger.info(f"Mastodon: {len(notes)} unanswered replies to handle.")
    if not notes:
        return 0
    bot, context = _make_bot(settings.telegram_bot_token), get_temporal_context()
    alerts = failed = 0
    for note in notes:
        try:
            draft = await _draft(note, context)
            auto = bool(draft) and not catchup and random.random() < settings.mastodon_auto_reply_share
            if auto:
                try:
                    url = await reply_on_mastodon(note.id, draft)
                    SafeLogger.info(f"Mastodon: automatic reply to {note.id}: {url or 'already answered'}")
                except ValueError as e:  # too long next to a content warning; retrying would not help
                    SafeLogger.info(f"Mastodon: {note.id} goes to Telegram: {e}")
                    auto = False
            if not auto:
                await _alert(bot, note, draft)
                alerts += 1
        except Exception as e:  # stays unseen, so the next run tries again; the others still go out
            failed += 1
            SafeLogger.error(f"Mastodon: reply {note.id} failed: {type(e).__name__}: {e}")
            continue
        seen.append(note.id)
        save_seen_interactions(seen)
    if failed:
        raise RuntimeError(f"{failed} of {len(notes)} replies failed")
    return alerts


async def mastodon_reply_stage() -> None:
    """Handle new Mastodon replies. Never raises: replies must not stop a post."""
    if (settings.is_dry_run or not settings.enable_interactions or not settings.enable_mastodon_comment_replies
            or not (settings.mastodon_token and settings.telegram_bot_token and settings.telegram_user_id)):
        return
    try:
        await process_replies()
    except Exception as e:
        SafeLogger.warn(f"Mastodon reply stage failed: {type(e).__name__}: {e}")

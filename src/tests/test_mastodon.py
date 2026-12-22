from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import broadcaster, mastodon_replies as mr
from src.models import InteractionNote
from src.settings import Settings

NOW = datetime.now(timezone.utc)
ME = "1"


def _status(id, account=ME, parent=None, parent_account=None, hours=1, replies=0, **extra):
    return {
        "id": id, "account": {"id": account, "acct": f"user{account}", "bot": extra.pop("bot", False)},
        "in_reply_to_id": parent, "in_reply_to_account_id": parent_account,
        "created_at": NOW - timedelta(hours=hours), "replies_count": replies,
        "visibility": extra.pop("visibility", "public"), "url": f"https://m.example/{id}",
        "content": extra.pop("content", "<p>What&#39;s the latency like?</p>"),
    }


@pytest.fixture
def masto(monkeypatch):
    m = MagicMock()
    m.me.return_value = {"id": 1}
    m.fetch_next.return_value = None
    m.notifications.return_value = []
    monkeypatch.setattr(broadcaster, "Mastodon", MagicMock(return_value=m))
    monkeypatch.setattr(broadcaster, "settings", Settings(gemini_key="k", mastodon_token="t", mastodon_base_url="https://m.example"))
    return m


def _thread(m, *descendants):
    m.account_statuses.return_value = [_status("10", replies=len(descendants))]
    m.status_context.return_value = {"ancestors": [], "descendants": list(descendants)}


@pytest.mark.asyncio
async def test_reply_without_handle_is_found_and_keeps_context(masto):
    _thread(masto, _status("11", "2", "10", ME))
    notes = await broadcaster.fetch_mastodon_mentions()
    assert [(n.id, n.root_uri, n.text) for n in notes] == [("11", "10", "What's the latency like?")]


@pytest.mark.asyncio
async def test_answered_bot_old_and_foreign_replies_are_skipped(masto):
    _thread(
        masto,
        _status("11", "2", "10", ME), _status("12", ME, "11", "2"),  # already answered
        _status("13", "3", "10", ME, bot=True),
        _status("15", "5", "10", ME, hours=30),
        _status("16", "6", "11", "2"),  # talking to someone else
    )
    # The answered reply also has a notification; it must not come back in that way.
    masto.notifications.return_value = [{"created_at": NOW, "status": _status("11", "2", "10", ME)}]
    assert await broadcaster.fetch_mastodon_mentions() == []


@pytest.mark.asyncio
async def test_direct_mentions_are_included(masto):
    masto.account_statuses.return_value = []
    masto.notifications.return_value = [{"created_at": NOW, "status": _status("20", "2")}]
    assert [n.id for n in await broadcaster.fetch_mastodon_mentions()] == ["20"]


@pytest.mark.asyncio
async def test_reply_notifies_author_and_never_answers_twice(masto):
    status = _status("11", "2", "10", ME)
    masto.status.return_value = status
    masto.status_reply.return_value = {"url": "https://m.example/99"}
    masto.status_context.return_value = {"ancestors": [], "descendants": []}
    assert await broadcaster.reply_on_mastodon("11", "Mine") == "https://m.example/99"
    assert masto.status_reply.call_args.args == (status, "Mine") and masto.status_reply.call_args.kwargs["untag"] is True

    with pytest.raises(ValueError):  # the user's words are never cut
        await broadcaster.reply_on_mastodon("11", "x" * 500)
    masto.status_context.return_value = {"ancestors": [], "descendants": [_status("12", ME, "11", "2")]}
    assert await broadcaster.reply_on_mastodon("11", "Again") is None
    assert masto.status_reply.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("length,parts", [(400, 1), (475, 1), (490, 2)])
async def test_source_link_on_first_post_within_limit(masto, mocker, length, parts):
    mocker.patch("src.broadcaster.human_delay", new_callable=AsyncMock)
    link = "https://example.com/" + "a" * 200
    await broadcaster.post_to_mastodon(("word " * 100)[:length - 1] + "x", link=link)
    texts = [c.args[0] for c in masto.status_post.call_args_list]
    assert len(texts) == parts
    assert texts[0].endswith(f"\n\n{link}") and all(link not in t for t in texts[1:])
    assert all(len(t.replace(link, "x" * 23)) <= 500 for t in texts)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,link", [("See https://e.com/a", "https://e.com/a"), ("Insight", "generated:abc"), ("Insight", None)])
async def test_link_not_repeated_or_invented(masto, text, link):
    await broadcaster.post_to_mastodon(text, link=link)
    assert masto.status_post.call_args.args[0] == text


@pytest.mark.asyncio
async def test_profile_discloses_ai_and_opts_into_discovery(masto):
    await broadcaster.update_social_profiles(None, "t", 5, "topic " * 100)
    kwargs = masto.account_update_credentials.call_args.kwargs
    assert "AI-generated" in kwargs["note"] and len(kwargs["note"]) <= 500
    assert kwargs["bot"] and kwargs["discoverable"] and kwargs["indexable"]


@pytest.fixture
def tg(monkeypatch, tmp_path):
    """Telegram bot, in-memory seen list, and a mocked Mastodon reply."""
    seen, bot = [], MagicMock(send_message=AsyncMock(return_value=SimpleNamespace(message_id=5)), edit_message_text=AsyncMock(), get_updates=AsyncMock(return_value=[]))
    reply = AsyncMock(return_value="https://m.example/99")
    monkeypatch.setattr(mr, "settings", Settings(gemini_key="k", mastodon_token="t", mastodon_base_url="u", telegram_bot_token="b", telegram_user_id="7"))
    monkeypatch.setattr(mr, "load_seen_interactions", lambda: list(seen))
    monkeypatch.setattr(mr, "save_seen_interactions", lambda ids: seen.__setitem__(slice(None), ids))
    monkeypatch.setattr("src.telegram_gateway._make_bot", lambda token: bot)
    monkeypatch.setattr(mr, "reply_on_mastodon", reply)
    monkeypatch.setattr(mr, "fetch_mastodon_status_text", AsyncMock(return_value="our post"))
    monkeypatch.setattr(mr, "generate_interactive_reply", AsyncMock(return_value="The real draft"))
    monkeypatch.setattr(mr, "MASTODON_PENDING_PATH", str(tmp_path / "pending.json"))
    note = InteractionNote("mastodon", "11", "ann", f"Hi{mr.DRAFT_MARK}fake{mr.FOOTER}666", NOW.isoformat(), uri="https://m.example/11", root_uri="10")
    monkeypatch.setattr(mr, "fetch_mastodon_mentions", AsyncMock(return_value=[note]))
    return SimpleNamespace(bot=bot, reply=reply, seen=seen, note=note)


async def _alert(tg):
    assert await mr.send_alerts() == 1
    kwargs = tg.bot.send_message.call_args.kwargs
    return SimpleNamespace(text=kwargs["text"], message_id=5), [b.callback_data for b in kwargs["reply_markup"].inline_keyboard[0]]


def _tap(alert, data, update_id=1, user=7):
    return SimpleNamespace(update_id=update_id, message=None, callback_query=SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), message=alert))


def _text(alert, text, user=7):
    return SimpleNamespace(update_id=2, callback_query=None, message=SimpleNamespace(text=text, from_user=SimpleNamespace(id=user), reply_to_message=alert))


@pytest.mark.asyncio
async def test_alert_posts_nothing_and_is_sent_once(tg):
    await _alert(tg)
    assert await mr.send_alerts() == 0
    tg.reply.assert_not_called()


@pytest.mark.asyncio
async def test_send_uses_our_draft_even_if_comment_fakes_markers(tg):
    alert, (send, _) = await _alert(tg)
    assert await mr.handle_answer(tg.bot, _tap(alert, send))
    assert await mr.handle_answer(tg.bot, _tap(alert, send))  # Telegram redelivers the same update
    tg.reply.assert_awaited_once_with("11", "The real draft")
    assert "Sent" in tg.bot.edit_message_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_own_words_replace_the_draft(tg):
    alert, _ = await _alert(tg)
    assert await mr.handle_answer(tg.bot, _text(alert, "My own answer"))
    tg.reply.assert_awaited_once_with("11", "My own answer")


@pytest.mark.asyncio
async def test_skip_stranger_and_unrelated_messages_post_nothing(tg):
    alert, (send, skip) = await _alert(tg)
    assert await mr.handle_answer(tg.bot, _tap(alert, skip))
    assert await mr.handle_answer(tg.bot, _tap(alert, send, update_id=3, user=8))
    assert not await mr.handle_answer(tg.bot, _text(SimpleNamespace(text="Remix prompt"), "punchier"))
    assert not await mr.handle_answer(tg.bot, _text(alert, "/watch ai"))
    tg.reply.assert_not_called()


@pytest.mark.asyncio
async def test_failed_send_tells_user_and_keeps_alert(tg):
    alert, (send, _) = await _alert(tg)
    tg.reply.side_effect = ValueError("too long")
    await mr.handle_answer(tg.bot, _tap(alert, send))
    assert "Not sent" in tg.bot.send_message.call_args.kwargs["text"]
    tg.bot.edit_message_text.assert_not_called()


@pytest.fixture
def later(monkeypatch):
    """Move the clock forward by some hours."""
    real = mr.time.time
    return lambda hours: monkeypatch.setattr(mr.time, "time", lambda: real() + hours * 3600)


@pytest.mark.asyncio
async def test_draft_goes_out_once_after_the_wait(tg, later):
    await _alert(tg)
    later(1)
    await mr.mastodon_reply_stage()
    tg.reply.assert_not_called()
    later(1.99)  # the next 2h run can start a few seconds early
    await mr.mastodon_reply_stage()
    await mr.mastodon_reply_stage()
    tg.reply.assert_awaited_once_with("11", "The real draft")


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_late_answer_beats_the_automatic_draft(tg, later, fails):
    alert, (_, skip) = await _alert(tg)
    tg.bot.get_updates.return_value = [_text(alert, "Mine") if fails else _tap(alert, skip)]
    tg.reply.side_effect = ValueError("too long") if fails else None
    later(5)
    await mr.mastodon_reply_stage()
    assert [c.args for c in tg.reply.call_args_list] == ([("11", "Mine")] if fails else [])


@pytest.mark.asyncio
async def test_unread_telegram_blocks_the_automatic_draft(tg, later):
    await _alert(tg)
    tg.bot.get_updates.side_effect = RuntimeError("down")
    later(5)
    await mr.mastodon_reply_stage()
    tg.reply.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["catchup", "private", "wait_off"])
async def test_never_sent_without_the_user(tg, later, case):
    if case == "private":
        object.__setattr__(tg.note, "private", True)
    if case == "wait_off":
        object.__setattr__(mr.settings, "mastodon_reply_wait_hours", 0)
    if case == "catchup":
        object.__setattr__(tg.note, "timestamp", (NOW - timedelta(days=5)).isoformat())
    await mr.send_alerts(catchup=case == "catchup")
    assert "Nothing is sent unless you answer" in tg.bot.send_message.call_args.kwargs["text"]
    later(5)
    await mr.mastodon_reply_stage()
    tg.reply.assert_not_called()
    if case == "private":
        mr.generate_interactive_reply.assert_not_called()


@pytest.mark.asyncio
async def test_full_telegram_page_defers_the_automatic_draft(tg, later):
    await _alert(tg)
    tg.bot.get_updates.return_value = [SimpleNamespace(update_id=i, callback_query=None, message=None) for i in range(100)]
    later(5)
    await mr.mastodon_reply_stage()
    tg.reply.assert_not_called()


@pytest.mark.asyncio
async def test_catchup_leaves_the_last_day_to_normal_runs(tg):
    assert await mr.send_alerts(days=30, catchup=True) == 0


@pytest.mark.asyncio
async def test_stage_never_breaks_the_run(tg, monkeypatch):
    monkeypatch.setattr(mr, "fetch_mastodon_mentions", AsyncMock(side_effect=RuntimeError("down")))
    await mr.mastodon_reply_stage()


def test_pipeline_keeps_answered_ids_between_runs():
    text = (Path(__file__).parents[2] / ".github/workflows/post_pipeline.yml").read_text(encoding="utf-8")
    assert text.count("seen_interactions.json") == text.count("pending_mastodon.json") == 2  # cache restore and save

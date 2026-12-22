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
@pytest.mark.parametrize("answered", [False, True])
async def test_notified_reply_to_an_old_post_is_found_unless_answered(masto, answered):
    masto.account_statuses.return_value = [_status("10", hours=24 * 30, replies=1)]
    masto.status.return_value = _status("10", hours=24 * 30, replies=1)
    reply = _status("11", "2", "10", ME)
    masto.status_context.return_value = {"ancestors": [], "descendants": [reply] + [_status("12", ME, "11", "2")] * answered}
    masto.notifications.return_value = [{"created_at": NOW, "status": reply}]
    assert [n.id for n in await broadcaster.fetch_mastodon_mentions()] == ([] if answered else ["11"])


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
    masto.status.return_value = {**status, "spoiler_text": "w" * 120}  # the inherited warning counts too
    with pytest.raises(ValueError):
        await broadcaster.reply_on_mastodon("11", "x" * 400)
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
async def test_cut_single_post_with_link_fits_limit(masto):
    link = "https://example.com/a"
    await broadcaster.post_to_mastodon("a" * 480, link=link, max_parts=1)
    (text,) = [c.args[0] for c in masto.status_post.call_args_list]
    assert text.endswith(link) and len(text.replace(link, "x" * 23)) <= 500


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
def tg(monkeypatch):
    """Telegram bot, in-memory seen list, one new reply, and a mocked Mastodon answer."""
    seen, bot = [], MagicMock(send_message=AsyncMock())
    reply = AsyncMock(return_value="https://m.example/99")
    monkeypatch.setattr(mr, "settings", Settings(gemini_key="k", mastodon_token="t", mastodon_base_url="u", telegram_bot_token="b", telegram_user_id="7"))
    monkeypatch.setattr(mr, "load_seen_interactions", lambda: list(seen))
    monkeypatch.setattr(mr, "save_seen_interactions", lambda ids: seen.__setitem__(slice(None), ids))
    monkeypatch.setattr("src.telegram_gateway._make_bot", lambda token: bot)
    monkeypatch.setattr(mr, "reply_on_mastodon", reply)
    monkeypatch.setattr(mr, "fetch_mastodon_status_text", AsyncMock(return_value="our post"))
    monkeypatch.setattr(mr, "generate_interactive_reply", AsyncMock(return_value="Use p99 < 100 ms"))
    note = InteractionNote("mastodon", "11", "ann", "Is <b>it</b> fast?", NOW.isoformat(), uri="https://m.example/11", root_uri="10")
    monkeypatch.setattr(mr, "fetch_mastodon_mentions", AsyncMock(return_value=[note]))
    return SimpleNamespace(bot=bot, reply=reply, seen=seen, note=note, roll=lambda n: monkeypatch.setattr(mr.random, "random", lambda: n))


@pytest.mark.asyncio
async def test_bot_answers_its_share_once(tg):
    tg.roll(0.49)
    assert await mr.process_replies() == 0
    await mr.process_replies()
    tg.reply.assert_awaited_once_with("11", "Use p99 < 100 ms")
    tg.bot.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_draft_that_does_not_fit_goes_to_telegram(tg):
    tg.roll(0)
    tg.reply.side_effect = ValueError("too long")
    assert await mr.process_replies() == 1
    tg.bot.send_message.assert_awaited_once()
    assert tg.seen == ["11"]


@pytest.mark.asyncio
async def test_user_share_goes_to_telegram_once_and_is_never_posted(tg):
    tg.roll(0.5)
    assert await mr.process_replies() == 1
    tg.roll(0)  # a later run must not pick it up
    assert await mr.process_replies() == 0
    tg.reply.assert_not_called()
    kwargs = tg.bot.send_message.call_args.kwargs
    assert "<code>@ann Use p99 &lt; 100 ms</code>" in kwargs["text"] and "&lt;b&gt;" in kwargs["text"]
    assert kwargs["reply_markup"].inline_keyboard[0][0].url == "https://m.example/11"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["catchup", "private", "share_zero"])
async def test_never_answered_by_the_bot(tg, case):
    tg.roll(0)
    if case == "private":
        object.__setattr__(tg.note, "private", True)
    if case == "share_zero":
        object.__setattr__(mr.settings, "mastodon_auto_reply_share", 0.0)
    if case == "catchup":
        object.__setattr__(tg.note, "timestamp", (NOW - timedelta(days=5)).isoformat())
    assert await mr.process_replies(catchup=case == "catchup") == 1
    tg.reply.assert_not_called()
    if case == "private":
        mr.generate_interactive_reply.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("catchup,expected", [(True, 60), (False, 5)])
async def test_catchup_covers_the_whole_backlog_and_normal_runs_are_capped(tg, catchup, expected):
    tg.roll(1)
    old = (NOW - timedelta(days=5)).isoformat()
    mr.fetch_mastodon_mentions.return_value = [InteractionNote("mastodon", str(i), "ann", "Hello there", old) for i in range(60)]
    assert await mr.process_replies(days=30, catchup=catchup) == expected


@pytest.mark.asyncio
async def test_catchup_leaves_the_last_day_to_normal_runs(tg):
    assert await mr.process_replies(days=30, catchup=True) == 0


@pytest.mark.asyncio
async def test_stage_never_breaks_the_run_and_retries_later(tg):
    tg.roll(0)
    other = InteractionNote("mastodon", "12", "bob", "And cost?", NOW.isoformat())
    mr.fetch_mastodon_mentions.return_value.append(other)
    tg.reply.side_effect = [RuntimeError("down"), "https://m.example/98"]
    await mr.mastodon_reply_stage()
    assert tg.seen == ["12"]


def test_pipeline_keeps_answered_ids_between_runs():
    text = (Path(__file__).parents[2] / ".github/workflows/post_pipeline.yml").read_text(encoding="utf-8")
    assert text.count("seen_interactions.json") == 2  # cache restore and save

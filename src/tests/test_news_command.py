import pytest
from unittest.mock import AsyncMock
from src import telegram_gateway as tg


def test_split_news_with_and_without_url():
    assert tg.split_news("Google launched X https://a.com/p") == ("Google launched X", "https://a.com/p")
    assert tg.split_news("Google launched X") == ("Google launched X", None)


def test_news_command_parsing():
    ok = tg.process_authorized_command("/news Google launched X https://example.com/a")
    assert ok["action"] == "news" and ok["topic"] == "Google launched X https://example.com/a"
    assert tg.process_authorized_command("/news Google launched X")["action"] == "news"
    assert tg.process_authorized_command("/news Hi http://127.0.0.1/x")["action"] == "news_invalid"


@pytest.mark.asyncio
async def test_abort_unapproved_requeues_and_raises(mocker, tmp_path):
    f = tmp_path / "pending.json"
    mocker.patch("src.config.PENDING_TOPIC_FILE_PATH", str(f))
    bot = mocker.patch("src.telegram_gateway._make_bot").return_value
    bot.send_message = AsyncMock()
    with pytest.raises(tg.ApprovalUnavailable):
        await tg._abort_unapproved(1, {"topic": "t u", "kind": "news"}, "Approval timed out.")
    assert '"kind": "news"' in f.read_text()
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_own_thread_parts_not_counted_as_replies():
    from src.engagement import _external_replies

    class R:
        def raise_for_status(self): pass
        def json(self):
            return {"thread": {"replies": [{"post": {"author": {"did": "me"}}}, {"post": {"author": {"did": "x"}}}]}}

    class C:
        async def get(self, *a, **k): return R()

    post = {"uri": "at://u", "replyCount": 2, "author": {"did": "me"}}
    assert await _external_replies(C(), post) == 1


@pytest.mark.asyncio
async def test_remix_prompts_include_source_text():
    from unittest.mock import AsyncMock, MagicMock
    from src.curator import remix_platform_draft, remix_all_drafts
    from src.models import PlatformDrafts

    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=MagicMock(
        text='{"bluesky": "A longer remixed Bluesky draft", "threads": "A longer remixed Threads draft", "mastodon": "A longer remixed Mastodon draft"}'
    ))
    ok, _ = await remix_platform_draft(client, "Short draft text here", "Elaborate", "Bluesky", source_text="Exports to 2D and 3D")
    assert ok
    assert "Exports to 2D and 3D" in client.aio.models.generate_content.call_args.kwargs["contents"]

    ok, _ = await remix_all_drafts(client, PlatformDrafts.from_single("Short draft text here"), "Elaborate", source_text="Built with game creators")
    assert ok
    assert "Built with game creators" in client.aio.models.generate_content.call_args.kwargs["contents"]
    # No source: prompt stays as before
    await remix_platform_draft(client, "Short draft text here", "Elaborate", "Bluesky")
    assert "Source Material" not in client.aio.models.generate_content.call_args.kwargs["contents"]

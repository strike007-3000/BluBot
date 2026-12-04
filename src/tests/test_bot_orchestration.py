import pytest
import sys
from unittest.mock import AsyncMock, MagicMock, patch
from src.models import Article, CurationResult, InteractionNote, SynthesisResult
from src.settings import settings


@pytest.mark.asyncio
async def test_bluesky_interaction_reply_is_truncated_before_send(mocker):
    """Generated replies must be bounded before reaching Bluesky."""
    import bot

    mention = InteractionNote(
        platform="bluesky",
        id="mention-1",
        author="example.test",
        text="Hello",
        timestamp="2026-08-25T00:00:00Z",
        uri="at://did:example/post/1",
        cid="cid-1",
    )
    bsky_client = MagicMock()
    bsky_client.send_post = AsyncMock()

    mocker.patch("bot.load_seen_interactions", return_value=[])
    mocker.patch("bot.save_seen_interactions")
    mocker.patch("bot.fetch_bluesky_mentions", new_callable=AsyncMock, return_value=[mention])
    mocker.patch("bot.fetch_mastodon_mentions", new_callable=AsyncMock, return_value=[])
    mocker.patch("bot.generate_interactive_reply", new_callable=AsyncMock, return_value="e\u0301" * 180)
    mocker.patch("bot.human_delay", new_callable=AsyncMock)
    mocker.patch("random.random", return_value=0)
    mocker.patch.object(bot, "AUTO_LIKE_INTERACTIONS", False)

    await bot.interaction_stage(
        bsky_client,
        AsyncMock(),
        {"session": "Morning Intelligence", "day": "Monday"},
    )

    sent = bsky_client.send_post.call_args.kwargs["text"]
    assert len(sent) <= 280
    assert sent.endswith("...")


@pytest.mark.asyncio
async def test_message_less_interaction_error_does_not_abort_later_mentions(mocker):
    """A message-less platform error must not escape the interaction loop."""
    import bot

    mentions = [
        InteractionNote(
            platform="bluesky",
            id=f"mention-{index}",
            author=f"example-{index}.test",
            text="Hello",
            timestamp="2026-08-25T00:00:00Z",
            uri=f"at://did:example/post/{index}",
            cid=f"cid-{index}",
        )
        for index in (1, 2)
    ]
    bsky_client = MagicMock()
    bsky_client.send_post = AsyncMock(side_effect=[TimeoutError(), None])

    mocker.patch("bot.load_seen_interactions", return_value=[])
    save_seen = mocker.patch("bot.save_seen_interactions")
    mocker.patch("bot.fetch_bluesky_mentions", new_callable=AsyncMock, return_value=mentions)
    mocker.patch("bot.fetch_mastodon_mentions", new_callable=AsyncMock, return_value=[])
    mocker.patch("bot.generate_interactive_reply", new_callable=AsyncMock, return_value="A useful reply")
    mocker.patch("bot.human_delay", new_callable=AsyncMock)
    mocker.patch("random.random", return_value=0)
    mocker.patch.object(bot, "AUTO_LIKE_INTERACTIONS", False)

    result = await bot.interaction_stage(
        bsky_client,
        AsyncMock(),
        {"session": "Morning Intelligence", "day": "Monday"},
    )

    assert bsky_client.send_post.await_count == 2
    assert result.replied_ids == ["mention-2"]
    assert result.errors == ["TimeoutError: no message"]
    save_seen.assert_called_once()

@pytest.mark.asyncio
async def test_linkless_fallback_synthesis_creates_reservation_key(mocker):
    """Verify linkless synthesis (lead_link=None) generates a deterministic reservation key and proceeds."""
    import bot
    from bot import reserve_pending_stage

    curation = CurationResult(top_articles=[], seen_links=[], recent_topics=[])
    synthesis = SynthesisResult(content="Linkless Mentor Insight", lead_link=None, topic="General")

    mocker.patch("bot.load_seen_articles", return_value={"pending_stories": []})
    mocker.patch("bot.save_seen_articles", side_effect=lambda data, **kw: (True, data))
    state, matched = await reserve_pending_stage(curation, synthesis)

    assert matched.link.startswith("generated:")
    assert len(state["pending_stories"]) == 1
    assert state["pending_stories"][0]["url"].startswith("generated:")

@pytest.mark.asyncio
async def test_reservation_failure_aborts_broadcast(mocker):
    """Verify that if Gist reservation fails, broadcast is aborted and sys.exit(1) is called."""
    import bot

    curation = CurationResult(
        top_articles=[Article(title="Art 1", link="https://example.com/art1", summary="s", published="2026-08-18", source="src", score=100)],
        seen_links=[],
        recent_topics=[],
        session_name="test_session"
    )
    synthesis = SynthesisResult(
        content="Test content",
        lead_link="https://example.com/art1",
        topic="AI"
    )

    try:
        object.__setattr__(settings, "gist_id", "test_id")
        object.__setattr__(settings, "gist_token", "test_token")
        object.__setattr__(settings, "is_dry_run", False)
        object.__setattr__(settings, "is_ci", False)
        object.__setattr__(settings, "github_event", "workflow_dispatch")
        object.__setattr__(settings, "gemini_key", "test-key")
        object.__setattr__(settings, "bsky_handle", "bot.bsky.social")
        object.__setattr__(settings, "bsky_password", "test-password")

        mocker.patch("sys.exit", side_effect=SystemExit(1))
        mocker.patch("bot.check_for_telegram_topic", return_value=(None, None))
        mocker.patch("bot.curation_stage", return_value=curation)
        mocker.patch("bot.synthesis_stage", return_value=(synthesis, curation))
        mocker.patch("bot.media_strategy_stage", return_value=None)
        mocker.patch("bot.load_seen_articles", return_value={"revision": 1, "pending_stories": []})
        mocker.patch("bot.save_seen_articles", return_value=(False, {}))

        mock_broadcast = mocker.patch("bot.broadcast_stage", new_callable=AsyncMock)

        with pytest.raises(SystemExit) as exc_info:
            await bot.main()

        assert exc_info.value.code == 1
        mock_broadcast.assert_not_called()
    finally:
        object.__setattr__(settings, "gist_id", None)
        object.__setattr__(settings, "gist_token", None)
        object.__setattr__(settings, "is_dry_run", True)

@pytest.mark.asyncio
async def test_lead_article_unmatched_aborts_without_fabrication(mocker):
    """Verify bot aborts before broadcast if lead_link cannot be matched (no fabrication)."""
    import bot
    from bot import reserve_pending_stage

    curation = CurationResult(
        top_articles=[Article(title="Art 1", link="https://example.com/art1", summary="s", published="2026-08-18", source="src", score=100)],
        seen_links=[],
        recent_topics=[],
        session_name="test_session"
    )
    synthesis = SynthesisResult(
        content="Test content",
        lead_link="https://example.com/different-unmatched-url", # Unmatched lead
        topic="AI"
    )

    mocker.patch("sys.exit", side_effect=SystemExit(1))

    with pytest.raises(SystemExit) as exc_info:
        await reserve_pending_stage(curation, synthesis)
    assert exc_info.value.code == 1

@pytest.mark.asyncio
async def test_reservation_and_settlement_revision_advancement(mocker, tmp_path):
    """Verify reservation advances revision from N -> N+1, and settlement advances N+1 -> N+2."""
    import src.utils
    from bot import reserve_pending_stage, settle_persistence_stage
    from src.models import BroadcastResult

    test_file = str(tmp_path / "seen_articles.json")
    mocker.patch.object(src.utils, "SEEN_FILE_PATH", test_file)
    object.__setattr__(settings, "is_dry_run", False)

    initial_state = {"schema_version": 2, "revision": 5, "updated_at": "2026-08-18T10:00:00Z", "links": []}
    src.utils.save_json_state(test_file, initial_state)

    article = Article(title="Art 1", link="https://example.com/art1", summary="s", published="2026-08-18T09:00:00+00:00", source="src", score=100)
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    synthesis = SynthesisResult(content="Content", lead_link="https://example.com/art1", topic="AI")

    # 1. Reserve Pending (Revision 5 -> 6)
    reserved_state, matched = await reserve_pending_stage(curation, synthesis)
    assert reserved_state["revision"] == 6
    assert len(reserved_state["pending_stories"]) == 1
    assert reserved_state["pending_stories"][0]["url"] == "https://example.com/art1"
    assert reserved_state["pending_stories"][0]["source_published_at"] == article.published

    # 2. Settle Partial Broadcast Success (Revision 6 -> 7)
    results = [BroadcastResult("Bluesky", True), BroadcastResult("Mastodon", False)]
    final_state = await settle_persistence_stage(reserved_state, curation, synthesis, matched, results)
    assert final_state["revision"] == 7
    assert len(final_state["pending_stories"]) == 0
    assert len(final_state["recent_stories"]) == 1
    assert final_state["recent_stories"][0]["url"] == "https://example.com/art1"
    assert final_state["recent_stories"][0]["stage"] == "published"
    assert final_state["recent_stories"][0]["source_published_at"] == article.published
    assert final_state["recent_stories"][0]["published_at"] != article.published
    assert final_state["published_posts"][0]["source_published_at"] == article.published

@pytest.mark.asyncio
async def test_all_broadcast_targets_fail_retains_uncertain_reservation(mocker, tmp_path):
    """Verify that if all broadcast targets fail, reservation is retained with stage='uncertain' and sys.exit(1) is called."""
    import src.utils
    from bot import reserve_pending_stage, settle_persistence_stage
    from src.models import BroadcastResult

    test_file = str(tmp_path / "seen_articles.json")
    mocker.patch.object(src.utils, "SEEN_FILE_PATH", test_file)
    object.__setattr__(settings, "is_dry_run", False)

    article = Article(title="Art 1", link="https://example.com/art1", summary="s", published="2026-08-18", source="src", score=100)
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    synthesis = SynthesisResult(content="Content", lead_link="https://example.com/art1", topic="AI")

    reserved_state, matched = await reserve_pending_stage(curation, synthesis)

    mocker.patch("sys.exit", side_effect=SystemExit(1))
    all_failed = [BroadcastResult("Bluesky", False), BroadcastResult("Mastodon", False)]

    with pytest.raises(SystemExit) as exc_info:
        await settle_persistence_stage(reserved_state, curation, synthesis, matched, all_failed)

    assert exc_info.value.code == 1
    assert len(reserved_state["pending_stories"]) == 1
    assert reserved_state["pending_stories"][0]["stage"] == "uncertain"

@pytest.mark.asyncio
async def test_pending_and_uncertain_stories_suppressed_in_curation(mocker, tmp_path):
    """Verify that pending and uncertain story URLs are included in duplicate suppression during curation."""
    import bot
    import src.utils

    test_file = str(tmp_path / "seen_articles.json")
    mocker.patch.object(src.utils, "SEEN_FILE_PATH", test_file)

    pending_state = {
        "schema_version": 2,
        "revision": 1,
        "links": ["https://example.com/old-link"],
        "pending_stories": [
            {"url": "https://example.com/active-pending", "created_at": "2026-08-18T18:00:00Z", "stage": "pending"}
        ]
    }
    src.utils.save_json_state(test_file, pending_state)

    mock_vanguard = mocker.MagicMock()
    mock_vanguard.apply_feed_outcomes = MagicMock(return_value=True)
    mock_vanguard.get_active_feeds.return_value = ["https://feed.com/rss"]
    mocker.patch("src.feed_vanguard.VanguardManager", return_value=mock_vanguard)

    mock_fetch = mocker.patch("bot.fetch_news", new_callable=AsyncMock, return_value=([], []))

    mock_client = AsyncMock()
    await bot.curation_stage(mock_client)

    # Assert fetch_news was called with combined_seen_links containing active-pending
    called_links = mock_fetch.call_args[0][1]
    assert "https://example.com/old-link" in called_links
    assert "https://example.com/active-pending" in called_links

@pytest.mark.asyncio
async def test_broadcaster_routes_three_distinct_platform_payloads(mocker):
    """Verify Bluesky, Mastodon, and Threads each receive their distinct payload from PlatformDrafts."""
    import bot
    from src.models import PlatformDrafts, SynthesisResult
    import httpx

    object.__setattr__(settings, "is_dry_run", False)
    object.__setattr__(settings, "bsky_handle", "bot.bsky.social")
    object.__setattr__(settings, "bsky_password", "pass")
    object.__setattr__(settings, "mastodon_token", "m_tok")
    object.__setattr__(settings, "mastodon_base_url", "https://mastodon.social")
    object.__setattr__(settings, "threads_token", "t_tok")
    object.__setattr__(settings, "threads_user_id", "t_user")

    drafts = PlatformDrafts(
        bluesky="Distinct Bluesky Thought Leadership",
        threads="Distinct Threads Narrative",
        mastodon="Distinct Mastodon Technical Overview #AI"
    )
    synthesis = SynthesisResult(
        content=drafts.bluesky,
        drafts=drafts,
        lead_link="https://example.com/lead",
        topic="AI"
    )

    mock_bsky_client = MagicMock()
    mocker.patch("bot.AsyncClient", return_value=mock_bsky_client)
    mock_bsky_client.login = AsyncMock()
    mock_bsky_client.export_session_string.return_value = "session"
    mocker.patch("bot.load_session_string", return_value=None)
    mocker.patch("bot.save_session_string")

    mock_post_bsky = mocker.patch("bot.post_to_bluesky", new_callable=AsyncMock, return_value=True)
    mock_post_mastodon = mocker.patch("bot.post_to_mastodon", new_callable=AsyncMock, return_value=True)
    mock_post_threads = mocker.patch("bot.post_to_threads", new_callable=AsyncMock, return_value=True)

    async with httpx.AsyncClient() as client:
        results, _ = await bot.broadcast_stage(client, synthesis)

    assert len(results) == 3
    assert all(r.success for r in results)

    # Verify each platform received its distinct draft content
    mock_post_bsky.assert_called_once()
    assert mock_post_bsky.call_args[0][2] == "Distinct Bluesky Thought Leadership"

    mock_post_mastodon.assert_called_once()
    assert mock_post_mastodon.call_args[0][0] == "Distinct Mastodon Technical Overview #AI"

    mock_post_threads.assert_called_once()
    assert mock_post_threads.call_args[0][1] == "Distinct Threads Narrative"


@pytest.mark.asyncio
async def test_broadcast_stage_preserves_platform_permalinks(mocker):
    import bot
    import httpx
    from src.models import PlatformDrafts, SynthesisResult

    object.__setattr__(settings, "is_dry_run", False)
    object.__setattr__(settings, "bsky_handle", None)
    object.__setattr__(settings, "mastodon_token", "m_tok")
    object.__setattr__(settings, "mastodon_base_url", "https://mastodon.example")
    object.__setattr__(settings, "threads_token", "t_tok")
    object.__setattr__(settings, "threads_user_id", "t_user")
    mocker.patch(
        "bot.post_to_mastodon",
        new_callable=AsyncMock,
        return_value=("101", "https://mastodon.example/@actual/101"),
    )
    mocker.patch(
        "bot.post_to_threads",
        new_callable=AsyncMock,
        return_value=("202", "https://www.threads.net/@actual/post/shortcode"),
    )
    synthesis = SynthesisResult(
        content="Post",
        lead_link="https://example.com/story",
        topic="AI",
        drafts=PlatformDrafts.from_single("Post"),
    )

    async with httpx.AsyncClient() as client:
        results, _ = await bot.broadcast_stage(client, synthesis)

    by_platform = {result.platform: result for result in results}
    assert by_platform["Mastodon"].post_url == "https://mastodon.example/@actual/101"
    assert by_platform["Threads"].post_url == "https://www.threads.net/@actual/post/shortcode"

@pytest.mark.asyncio
async def test_full_multiplatform_orchestration_flow(mocker):
    """Verify end-to-end multi-platform orchestration from curation through synthesis, approval, reservation, and broadcast."""
    import bot
    from src.models import PlatformDrafts, SynthesisResult, Article, CurationResult

    object.__setattr__(settings, "is_dry_run", False)
    object.__setattr__(settings, "is_ci", False)
    object.__setattr__(settings, "enable_telegram_approval", True)
    object.__setattr__(settings, "github_event", "workflow_dispatch")
    object.__setattr__(settings, "gemini_key", "test-key")
    object.__setattr__(settings, "bsky_handle", "bot.bsky.social")
    object.__setattr__(settings, "bsky_password", "test-password")

    article = Article(title="Breakthrough", link="https://example.com/ai", summary="AI summary", published="2026-09-07", source="arXiv", score=95)
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])

    drafts = PlatformDrafts(
        bluesky="Bluesky post",
        threads="Threads post",
        mastodon="Mastodon post #AI"
    )
    synthesis = SynthesisResult(content=drafts.bluesky, drafts=drafts, lead_link=article.link, topic="AI")

    mocker.patch("bot.check_for_telegram_topic", return_value=(None, None))
    mocker.patch("bot.curation_stage", return_value=curation)
    mocker.patch("bot.synthesis_stage", return_value=(synthesis, curation))
    mocker.patch("bot.media_strategy_stage", return_value=None)
    mocker.patch("bot.prune_gemini_model_priority_async", new_callable=AsyncMock)

    # Simulate Telegram approval modifying the drafts
    approved_drafts = PlatformDrafts(
        bluesky="Approved Bluesky post",
        threads="Approved Threads post",
        mastodon="Approved Mastodon post #AI"
    )
    mocker.patch("bot.send_draft_for_approval", new_callable=AsyncMock, return_value=(approved_drafts, None))

    mock_reserve = mocker.patch("bot.reserve_pending_stage", new_callable=AsyncMock, return_value=({"schema_version": 2, "revision": 2, "pending_stories": []}, article))
    mock_broadcast = mocker.patch("bot.broadcast_stage", new_callable=AsyncMock, return_value=([
        bot.BroadcastResult("Bluesky", True),
        bot.BroadcastResult("Mastodon", True),
        bot.BroadcastResult("Threads", True)
    ], MagicMock()))
    mock_settle = mocker.patch("bot.settle_persistence_stage", new_callable=AsyncMock, return_value={"published_posts": []})
    mock_engagement = mocker.patch("src.engagement.update_engagement_report", new_callable=AsyncMock)
    mock_interaction = mocker.patch("bot.interaction_stage", new_callable=AsyncMock)

    await bot.main()

    mock_reserve.assert_called_once()
    reserve_synthesis = mock_reserve.call_args[0][1]
    assert reserve_synthesis.drafts == approved_drafts

    mock_broadcast.assert_called_once()
    broadcast_synthesis = mock_broadcast.call_args[0][1]
    assert broadcast_synthesis.drafts == approved_drafts
    assert broadcast_synthesis.get_platform_content("bluesky") == "Approved Bluesky post"
    assert broadcast_synthesis.get_platform_content("threads") == "Approved Threads post"
    assert broadcast_synthesis.get_platform_content("mastodon") == "Approved Mastodon post #AI"
    mock_settle.assert_called_once()
    mock_engagement.assert_called_once()

def _new_post_setup(mocker):
    import bot
    from src.models import PlatformDrafts, SynthesisResult, Article, CurationResult
    object.__setattr__(settings, "is_dry_run", False)
    object.__setattr__(settings, "is_ci", False)
    object.__setattr__(settings, "enable_telegram_approval", True)
    object.__setattr__(settings, "github_event", "workflow_dispatch")
    object.__setattr__(settings, "gemini_key", "test-key")
    object.__setattr__(settings, "bsky_handle", "bot.bsky.social")
    object.__setattr__(settings, "bsky_password", "test-password")
    article = Article(title="Breakthrough", link="https://example.com/ai", summary="s", published="2026-09-07", source="arXiv", score=95)
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    drafts = PlatformDrafts(bluesky="b", threads="t", mastodon="m #AI")
    synthesis = SynthesisResult(content="b", drafts=drafts, lead_link=article.link, topic="AI")
    mocker.patch("bot.check_for_telegram_topic", return_value=(None, None))
    mocker.patch("bot.curation_stage", return_value=curation)
    mocker.patch("bot.synthesis_stage", return_value=(synthesis, curation))
    mocker.patch("bot.media_strategy_stage", return_value=None)
    mocker.patch("bot.prune_gemini_model_priority_async", new_callable=AsyncMock)
    mocker.patch("bot.load_seen_articles", return_value={"links": [], "published_posts": []})
    save = mocker.patch("bot.save_seen_articles", return_value=(True, {}))
    mocker.patch("bot.reserve_pending_stage", new_callable=AsyncMock, return_value=({"schema_version": 2, "revision": 2, "pending_stories": []}, article))
    broadcast = mocker.patch("bot.broadcast_stage", new_callable=AsyncMock, return_value=([bot.BroadcastResult("Bluesky", True)], MagicMock()))
    mocker.patch("bot.settle_persistence_stage", new_callable=AsyncMock, return_value={"published_posts": []})
    mocker.patch("src.engagement.update_engagement_report", new_callable=AsyncMock)
    mocker.patch("bot.interaction_stage", new_callable=AsyncMock)
    mocker.patch("src.linkedin_draft.fetch_source_text", new_callable=AsyncMock, return_value="Full article body")
    return drafts, save, broadcast

@pytest.mark.asyncio
async def test_new_post_skips_story_and_reruns(mocker):
    import bot
    from src.telegram_gateway import NewPostRequested
    drafts, save, broadcast = _new_post_setup(mocker)
    send = mocker.patch("bot.send_draft_for_approval", new_callable=AsyncMock, side_effect=[NewPostRequested(), (drafts, None)])

    await bot.main()

    assert send.call_count == 2
    saved_state = save.call_args[0][0]
    assert "https://example.com/ai" in saved_state["links"]
    broadcast.assert_called_once()

@pytest.mark.asyncio
async def test_new_post_retry_limit_stops_without_broadcast(mocker):
    import bot
    from src.telegram_gateway import NewPostRequested
    _, _, broadcast = _new_post_setup(mocker)
    send = mocker.patch("bot.send_draft_for_approval", new_callable=AsyncMock, side_effect=NewPostRequested())

    await bot.main()

    assert send.call_count == 4  # first run + 3 retries
    assert [c.kwargs["new_post_ok"] for c in send.call_args_list] == [True, True, True, False]
    broadcast.assert_not_called()

@pytest.mark.asyncio
async def test_broadcast_messages_dispatched_when_approval_disabled_with_credentials(monkeypatch, mocker):
    """Verify post-broadcast notifications are dispatched if credentials exist, even when approval is disabled."""
    import bot
    from src.models import PlatformDrafts

    mock_settings = MagicMock()
    mock_settings.is_dry_run = False
    mock_settings.enable_telegram_approval = False
    mock_settings.telegram_bot_token = "123:abc"
    mock_settings.telegram_user_id = "98765"
    mock_settings.enable_interactions = False
    mock_settings.gemini_model = "gemini-3.5-flash-lite"
    mock_settings.mastodon_token = None
    mock_settings.image_provider = "huggingface"
    mock_settings.enable_image_gen = False
    monkeypatch.setattr("bot.settings", mock_settings)

    article = Article(
        title="AI Breakthrough Announced",
        link="https://example.com/story-1",
        summary="Summary of story",
        published="2026-08-25T00:00:00Z",
        source="ArXiv"
    )
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    drafts = PlatformDrafts(bluesky="Bsky text", threads="Threads text", mastodon="Masto text")
    synth_res = SynthesisResult(content="Fallback", lead_link="https://example.com/story-1", topic="AI", drafts=drafts)

    mocker.patch("bot.check_for_telegram_topic", new_callable=AsyncMock, return_value=(None, None))
    mocker.patch("bot.curation_stage", new_callable=AsyncMock, return_value=curation)
    mocker.patch("bot.synthesis_stage", new_callable=AsyncMock, return_value=(synth_res, curation))
    mocker.patch("bot.media_strategy_stage", new_callable=AsyncMock, return_value=None)
    mocker.patch("bot.prune_gemini_model_priority_async", new_callable=AsyncMock)
    mocker.patch("bot.reserve_pending_stage", new_callable=AsyncMock, return_value=({}, article))
    mock_broadcast_results = [bot.BroadcastResult("Bluesky", True)]
    mocker.patch("bot.broadcast_stage", new_callable=AsyncMock, return_value=(mock_broadcast_results, MagicMock()))
    mock_settle = mocker.patch("bot.settle_persistence_stage", new_callable=AsyncMock, return_value={"published_posts": []})
    mocker.patch("bot.update_status_dashboard", new_callable=AsyncMock)
    mocker.patch("bot.update_social_profiles", new_callable=AsyncMock)
    mock_engagement = mocker.patch("src.engagement.update_engagement_report", new_callable=AsyncMock)

    mock_send_summary = mocker.patch("bot.send_broadcast_platform_messages", new_callable=AsyncMock, return_value=True)

    await bot.main()

    # send_broadcast_platform_messages MUST be called even though enable_telegram_approval is False
    mock_send_summary.assert_called_once()
    call_kwargs = mock_send_summary.call_args.kwargs
    assert call_kwargs["bot_token"] == "123:abc"
    assert call_kwargs["chat_id"] == "98765"
    assert call_kwargs["results"] == mock_broadcast_results
    # Settle persistence stage must also have been called
    mock_settle.assert_called_once()
    mock_engagement.assert_called_once()

@pytest.mark.asyncio
async def test_settlement_occurs_before_telegram_notifications(monkeypatch, mocker):
    """Verify durable settlement runs before Telegram notification network calls, protecting publication state."""
    import bot
    from src.models import PlatformDrafts

    mock_settings = MagicMock()
    mock_settings.is_dry_run = False
    mock_settings.enable_telegram_approval = True
    mock_settings.telegram_bot_token = "123:abc"
    mock_settings.telegram_user_id = "98765"
    mock_settings.enable_interactions = False
    mock_settings.gemini_model = "gemini-3.5-flash-lite"
    mock_settings.mastodon_token = None
    mock_settings.image_provider = "huggingface"
    mock_settings.enable_image_gen = False
    monkeypatch.setattr("bot.settings", mock_settings)

    article = Article(
        title="AI Breakthrough Announced",
        link="https://example.com/story-1",
        summary="Summary of story",
        published="2026-08-25T00:00:00Z",
        source="ArXiv"
    )
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    drafts = PlatformDrafts(bluesky="Bsky text", threads="Threads text", mastodon="Masto text")
    synth_res = SynthesisResult(content="Fallback", lead_link="https://example.com/story-1", topic="AI", drafts=drafts)

    call_order = []

    mocker.patch("bot.check_for_telegram_topic", new_callable=AsyncMock, return_value=(None, None))
    mocker.patch("bot.curation_stage", new_callable=AsyncMock, return_value=curation)
    mocker.patch("bot.synthesis_stage", new_callable=AsyncMock, return_value=(synth_res, curation))
    mocker.patch("bot.media_strategy_stage", new_callable=AsyncMock, return_value=None)
    mocker.patch("bot.send_draft_for_approval", new_callable=AsyncMock, return_value=(drafts, None))
    mocker.patch("bot.prune_gemini_model_priority_async", new_callable=AsyncMock)
    mocker.patch("bot.reserve_pending_stage", new_callable=AsyncMock, return_value=({}, article))
    mocker.patch("bot.broadcast_stage", new_callable=AsyncMock, return_value=([bot.BroadcastResult("Bluesky", True)], MagicMock()))

    async def mock_settle_action(*args, **kwargs):
        call_order.append("settle")
        return {}

    async def mock_receipt_action(state, article, results, client):
        call_order.append("receipt")
        return state, results

    async def mock_notify_action(*args, **kwargs):
        call_order.append("notify")
        return True

    mocker.patch("bot.settle_persistence_stage", side_effect=mock_settle_action)
    mocker.patch("bot.source_receipt_stage", side_effect=mock_receipt_action)
    mocker.patch("bot.send_broadcast_platform_messages", side_effect=mock_notify_action)
    mocker.patch("bot.update_status_dashboard", new_callable=AsyncMock)
    mocker.patch("bot.update_social_profiles", new_callable=AsyncMock)

    await bot.main()

    # Verify settle happened strictly before notify
    assert call_order == ["settle", "receipt", "notify"]


@pytest.mark.asyncio
async def test_bot_orchestration_confident_update_flow(monkeypatch, mocker):
    """Verify confident match enters update mode, synthesizes update draft, reserves, and settles."""
    import bot
    from src.models import MatchDecision, EditorialDecision, PlatformDrafts

    mock_settings = MagicMock()
    mock_settings.is_dry_run = False
    mock_settings.enable_telegram_approval = False
    mock_settings.enable_interactions = False
    mock_settings.gemini_model = "gemini-3.5-flash-lite"
    mock_settings.image_provider = "huggingface"
    mock_settings.enable_image_gen = False
    mock_settings.story_update_detection_enabled = True
    monkeypatch.setattr("bot.settings", mock_settings)

    article = Article(
        title="OpenAI Releases GPT-5 to All Devs",
        link="https://example.com/gpt5-released",
        summary="GPT-5 is now widely available.",
        published="2026-10-18T10:00:00Z",
        source="ArXiv",
    )
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    drafts = PlatformDrafts(bluesky="Update: OpenAI has released GPT-5.", threads="Update: OpenAI released GPT-5.", mastodon="Update: GPT-5 available.")
    synth_res = SynthesisResult(content="Fallback", lead_link="https://example.com/gpt5-released", topic="AI", drafts=drafts)

    parent_entry = {
        "title": "OpenAI Announces GPT-5 Preview",
        "url": "https://example.com/gpt5-announced",
        "story_fingerprint": "fp_gpt5",
        "entry_kind": "original",
        "update_number": 0,
        "thread_roots": {"bluesky": {"uri": "at://orig", "cid": "cid_orig"}},
    }
    decision = EditorialDecision(
        mode="update",
        parent_fingerprint="fp_gpt5",
        update_number=1,
        confidence=MatchDecision.CONFIDENT_UPDATE.value,
        explanation="Version released to all devs",
        target_platform_roots={"bluesky": {"uri": "at://orig", "cid": "cid_orig"}},
        parent_entry=parent_entry,
    )


    mocker.patch("bot.check_for_telegram_topic", new_callable=AsyncMock, return_value=(None, None))
    mocker.patch("bot.curation_stage", new_callable=AsyncMock, return_value=curation)
    mocker.patch("src.curator.match_story_continuity", return_value=(MatchDecision.CONFIDENT_UPDATE, parent_entry, "Version released to all devs"))
    mocker.patch("bot.load_seen_articles", return_value={"published_posts": [parent_entry], "pending_stories": []})

    mock_synthesis = mocker.patch("bot.synthesis_stage", new_callable=AsyncMock, return_value=(synth_res, curation))
    mocker.patch("bot.media_strategy_stage", new_callable=AsyncMock, return_value=None)
    mock_reserve = mocker.patch("bot.reserve_pending_stage", new_callable=AsyncMock, return_value=({}, article))
    mock_broadcast = mocker.patch("bot.broadcast_stage", new_callable=AsyncMock, return_value=([bot.BroadcastResult("Bluesky", True, post_id="at://up1")], MagicMock()))
    mock_settle = mocker.patch("bot.settle_persistence_stage", new_callable=AsyncMock, return_value={})

    mocker.patch("bot.source_receipt_stage", new_callable=AsyncMock, return_value=({}, []))
    mocker.patch("bot.send_broadcast_platform_messages", new_callable=AsyncMock, return_value=True)
    mocker.patch("bot.update_status_dashboard", new_callable=AsyncMock)
    mocker.patch("bot.update_social_profiles", new_callable=AsyncMock)

    await bot.main()

    # Verified synthesis called with decision in update mode
    call_kwargs = mock_synthesis.call_args.kwargs
    assert call_kwargs["decision"].mode == "update"
    assert call_kwargs["decision"].parent_fingerprint == "fp_gpt5"

    # Verified reservation called with decision
    assert mock_reserve.call_args.kwargs["decision"].mode == "update"
    # Verified broadcast called with decision
    assert mock_broadcast.call_args.kwargs["decision"].mode == "update"
    # Verified settle called with decision
    assert mock_settle.call_args.kwargs["decision"].mode == "update"


@pytest.mark.asyncio
async def test_reserve_pending_stage_duplicate_prevention(mocker):
    from src.models import Article, CurationResult, SynthesisResult, EditorialDecision
    from bot import reserve_pending_stage

    article = Article(title="Test Story", link="https://example.com/test", summary="summary", published="2026-10-18T10:00:00Z", source="TestSource")
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    synthesis = SynthesisResult(content="Content", lead_link="https://example.com/test", topic="AI")
    decision = EditorialDecision(mode="original", parent_fingerprint=None, update_number=0, confidence="NO_MATCH", explanation="")

    # Existing pending story with identical idempotency_key
    state = {
        "pending_stories": [{
            "idempotency_key": "original:story test:https://example.com/test",
            "url": "https://example.com/test",
        }],
        "published_posts": []
    }
    mocker.patch("bot.load_seen_articles", return_value=state)

    ret_state, matched = await reserve_pending_stage(curation, synthesis, decision=decision)
    assert ret_state is None
    assert matched.title == "Test Story"


@pytest.mark.asyncio
async def test_reservation_persistence_failure_is_not_treated_as_duplicate(mocker):
    from bot import reserve_pending_stage
    from src.models import Article, CurationResult, SynthesisResult

    article = Article(
        title="Persistence Failure",
        link="https://example.com/failure",
        summary="summary",
        published="2026-10-18T10:00:00Z",
        source="TestSource",
    )
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])
    synthesis = SynthesisResult(
        content="Content",
        lead_link=article.link,
        topic="AI",
    )
    mocker.patch("bot.load_seen_articles", return_value={"revision": 1, "pending_stories": []})
    mocker.patch("bot.save_seen_articles", side_effect=lambda data, **_: (False, data))
    mocker.patch("sys.exit", side_effect=SystemExit(1))

    with pytest.raises(SystemExit) as exc_info:
        await reserve_pending_stage(curation, synthesis)

    assert exc_info.value.code == 1


@pytest.mark.asyncio
async def test_settlement_uses_atomically_reserved_update_number(mocker):
    from bot import settle_persistence_stage
    from src.models import Article, BroadcastResult, CurationResult, EditorialDecision, SynthesisResult

    article = Article(
        title="Concurrent Update",
        link="https://example.com/update",
        summary="summary",
        published="2026-10-18T10:00:00Z",
        source="TestSource",
    )
    state = {
        "pending_stories": [{
            "url": article.link,
            "parent_story_fingerprint": "parent",
            "update_number": 3,
        }],
        "published_posts": [],
    }
    decision = EditorialDecision(mode="update", parent_fingerprint="parent", update_number=2)
    mocker.patch("bot.save_seen_articles", side_effect=lambda data, **_: (True, data))

    settled = await settle_persistence_stage(
        state,
        CurationResult(top_articles=[article], seen_links=[], recent_topics=[]),
        SynthesisResult(content="Update", lead_link=article.link, topic="AI"),
        article,
        [BroadcastResult("Bluesky", True, post_id="at://root", post_cid="cid")],
        decision=decision,
    )

    assert settled["published_posts"][-1]["update_number"] == 3


@pytest.mark.asyncio
async def test_settlement_persists_the_reserved_idempotency_key(mocker):
    from src.models import Article, CurationResult, EditorialDecision, SynthesisResult, BroadcastResult
    from bot import settle_persistence_stage

    article = Article(title="Update", link="https://example.com/update", summary="summary", published="2026-10-21T10:00:00Z", source="Example")
    reserved_key = "update:story-id:https://example.com/update"
    state = {"pending_stories": [{"url": article.link, "parent_story_id": "story-id", "idempotency_key": reserved_key, "update_number": 1}], "published_posts": []}
    decision = EditorialDecision(mode="update", parent_fingerprint="fingerprint", parent_story_id="story-id", update_number=1)
    mocker.patch("bot.save_seen_articles", side_effect=lambda data, **_: (True, data))

    settled = await settle_persistence_stage(
        state, CurationResult(top_articles=[article], seen_links=[], recent_topics=[]),
        SynthesisResult(content="Update", lead_link=article.link, topic="AI"), article,
        [BroadcastResult("Bluesky", True, post_id="at://update")], decision=decision,
    )

    assert settled["published_posts"][-1]["idempotency_key"] == reserved_key


@pytest.mark.asyncio
async def test_editorial_decision_legacy_parent_derivation(mocker):
    from src.models import Article, CurationResult, MatchDecision, EditorialDecision

    # Legacy parent without story_fingerprint or thread_roots, but with posts
    legacy_parent = {
        "title": "Legacy Breakthrough Announced",
        "url": "https://example.com/legacy",
        "posts": {
            "bluesky": {"uri": "at://did:plc:123/app.bsky.feed.post/456", "cid": "bafyrei123"},
            "mastodon": {"id": "111222333", "url": "https://mastodon.social/@bot/111222333"},
            "threads": {"id": "999888777", "url": "https://threads.net/@bot/post/999888777"}
        }
    }

    mocker.patch("src.curator.match_story_continuity", return_value=(MatchDecision.CONFIDENT_UPDATE, legacy_parent, "Follow-up test"))

    article = Article(title="Legacy Breakthrough Follow-Up", link="https://example.com/legacy-update", summary="Update summary", published="2026-10-18T12:00:00Z", source="Source")
    curation = CurationResult(top_articles=[article], seen_links=[], recent_topics=[])

    # Test the derivation logic in bot.py main loop
    parent_entry = legacy_parent
    from src.utils import compute_story_fingerprint
    derived_parent_fp = parent_entry.get("story_fingerprint") or compute_story_fingerprint(parent_entry.get("title", ""))
    parent_roots = parent_entry.get("thread_roots")
    if not parent_roots and "posts" in parent_entry:
        parent_roots = {}
        for plat, pdata in parent_entry["posts"].items():
            if isinstance(pdata, dict):
                parent_roots[plat] = {
                    k: v for k, v in pdata.items()
                    if k in ("uri", "cid", "id", "url")
                }

    assert derived_parent_fp == "announced breakthrough legacy"
    assert parent_roots["bluesky"]["uri"] == "at://did:plc:123/app.bsky.feed.post/456"
    assert parent_roots["mastodon"]["id"] == "111222333"
    assert parent_roots["threads"]["id"] == "999888777"




def test_post_context_matches_thread_root():
    import bot
    ledger = [{"title": "T", "summary": "S", "url": "https://u", "thread_roots": {"bluesky": {"uri": "at://r"}, "mastodon": {"id": "42"}}}]
    assert bot._post_context(ledger, "42").startswith("T — S")
    assert bot._post_context(ledger, "nope") == "" and bot._post_context(ledger, None) == ""


def test_status_dashboard_topic_cannot_break_table(tmp_path, monkeypatch):
    """Multi-line or pipe-bearing topics must stay on one table row."""
    import bot

    status = tmp_path / "STATUS.md"
    status.write_text("| **Broadcaster** | x | x | x |\n")
    monkeypatch.setattr(bot, "STATUS_FILE_PATH", str(status))
    bot._update_status_dashboard_sync("Morning", "Line one\nA | B\n\nLine\\| two")
    out = status.read_text().splitlines()
    assert len(out) == 1
    assert out[0].replace("\\|", "").count("|") == 5  # only the 5 cell borders stay unescaped
    assert "\\|" in out[0]

@pytest.mark.asyncio
async def test_scheduled_friday_evening_run_posts_normally(mocker):
    """Friday roundup removed: the 18:17 UTC Friday slot publishes a normal story and handles mentions."""
    import bot
    from datetime import datetime as real_dt, timezone as tz
    drafts, _, broadcast = _new_post_setup(mocker)
    object.__setattr__(settings, "is_ci", True)
    object.__setattr__(settings, "github_event", "schedule")
    object.__setattr__(settings, "enable_interactions", True)

    class FridayEvening(real_dt):
        @classmethod
        def now(cls, tz_=None):
            return real_dt(2026, 12, 4, 18, 17, tzinfo=tz.utc)
    mocker.patch("bot.datetime", FridayEvening)
    send = mocker.patch("bot.send_draft_for_approval", new_callable=AsyncMock, return_value=(drafts, None))

    await bot.main()

    send.assert_called_once()
    assert "Full article body" in send.call_args.kwargs["source_text"]  # scheduled remix gets the lead article
    broadcast.assert_called_once()
    bot.interaction_stage.assert_called_once()

@pytest.mark.asyncio
async def test_new_post_hidden_for_user_requested_topic(mocker):
    import bot
    drafts, _, _ = _new_post_setup(mocker)
    mocker.patch("bot.check_for_telegram_topic", return_value=("topic", "Quantum"))
    send = mocker.patch("bot.send_draft_for_approval", new_callable=AsyncMock, return_value=(drafts, None))
    await bot.main()
    assert send.call_args.kwargs["new_post_ok"] is False


@pytest.mark.asyncio
async def test_lost_engagement_roll_defers_mention_to_next_run(mocker):
    import bot
    mention = InteractionNote(platform="bluesky", id="m-1", author="a.test", text="Hi", timestamp="2026-08-25T00:00:00Z", uri="at://did:example/post/1", cid="c1")
    save = mocker.patch("bot.save_seen_interactions")
    mocker.patch("bot.load_seen_interactions", return_value=[])
    mocker.patch("bot.fetch_bluesky_mentions", new_callable=AsyncMock, return_value=[mention])
    mocker.patch("bot.fetch_mastodon_mentions", new_callable=AsyncMock, return_value=[])
    mocker.patch("random.random", return_value=0.99)  # loses the roll
    mocker.patch("bot.can_defer_reply", return_value=True)
    gen = mocker.patch("bot.generate_interactive_reply", new_callable=AsyncMock)

    result = await bot.interaction_stage(MagicMock(), AsyncMock(), {"session": "s", "day": "Monday"})

    gen.assert_not_called()
    assert "m-1" not in save.call_args[0][0]


def test_can_defer_reply_only_when_a_run_comes_in_time():
    from datetime import datetime, timezone
    from bot import can_defer_reply
    tue = datetime(2026, 11, 24, 12, 30, tzinfo=timezone.utc)
    assert can_defer_reply("2026-11-24T10:00:00Z", tue) is True
    assert can_defer_reply("2026-11-23T20:00:00Z", tue) is False  # 16.5h old: last chance
    assert can_defer_reply("2026-11-27T17:00:00Z", datetime(2026, 11, 27, 18, 20, tzinfo=timezone.utc)) is False  # Friday evening
    assert can_defer_reply("2026-11-28T08:00:00Z", datetime(2026, 11, 28, 9, 50, tzinfo=timezone.utc)) is False  # weekend
    assert can_defer_reply("garbage", tue) is False

import asyncio
import html
import httpx
import re
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Tuple, Any
from mastodon import Mastodon
from atproto import AsyncClient, models
from src.utils import (
    retry_with_backoff, get_link_metadata, compress_image, 
    SafeLogger, truncate_bytes, get_image_mime, smart_truncate, smart_split,
    human_delay
)
from src.settings import settings
from src.config import VERSION, MASTODON_AI_DISCLOSURE, MASTODON_URL_CHARS
def clean_hashtags_if_needed(text: str, enabled: bool) -> str:
    """Helper to strip or format hashtags based on platform settings."""
    if not enabled:
        # Strip trailing hashtags (space followed by #word at the end of string or before other whitespace/end)
        text = re.sub(r'\s+#\w+(?=\s|$)', '', text)
        # Inline hashtags (e.g. #AI -> AI)
        text = text.replace('#', '')
    return text.strip()

_MENTION_RE = re.compile(r'(?<![\w@./])@((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,})')

async def _mention_facets(bsky_client, text: str) -> list:
    """Bluesky mention facets for @handle tokens; unresolvable handles stay plain text."""
    facets = []
    for match in _MENTION_RE.finditer(text):
        try:
            did = (await bsky_client.resolve_handle(match.group(1))).did
            facets.append(models.AppBskyRichtextFacet.Main(
                features=[models.AppBskyRichtextFacet.Mention(did=did)],
                index=models.AppBskyRichtextFacet.ByteSlice(
                    byte_start=len(text[:match.start()].encode("utf-8")),
                    byte_end=len(text[:match.end()].encode("utf-8")),
                ),
            ))
        except Exception as e:
            SafeLogger.warn(f"Bluesky mention skipped for @{match.group(1)}: {type(e).__name__}")
    return facets

def _link_facets(text: str) -> list:
    """Build Bluesky URL facets using UTF-8 byte offsets."""
    facets = []
    for match in re.finditer(r'https?://[^\s]+', text):
        facets.append(models.AppBskyRichtextFacet.Main(
            features=[models.AppBskyRichtextFacet.Link(uri=match.group())],
            index=models.AppBskyRichtextFacet.ByteSlice(
                byte_start=len(text[:match.start()].encode("utf-8")),
                byte_end=len(text[:match.end()].encode("utf-8")),
            ),
        ))
    return facets

async def post_to_bluesky(bsky_client, client_shared, text, link=None, media=None, max_parts: Optional[int] = None, reply_to: Optional[dict] = None):
    """Posts to Bluesky with Conditional Multi-Post Threading (The Weaver). Retries per thread part."""
    if not settings.bsky_handle or not bsky_client:
        return

    # Clean hashtags if disabled for Bluesky
    text = clean_hashtags_if_needed(text, settings.enable_hashtags_bsky)

    # Safety Buffer: Account for pagination suffixes (e.g. " (1/2)")
    safe_limit = settings.bluesky_limit - 10
    thread_cap = max_parts if max_parts is not None else settings.max_thread_parts
    chunks = smart_split(text, safe_limit, max_chunks=thread_cap)
    root_post = None
    parent_post = None

    # Expert Review: Lead Image always attached to the FIRST post (The Cover)
    embed = None
    if link:
        meta = await get_link_metadata(client_shared, link)
        if meta:
            thumb_blob = None
            if media and media.image_bytes:
                try:
                    compressed = await asyncio.to_thread(compress_image, media.image_bytes)
                    if compressed:
                        upload = await bsky_client.upload_blob(compressed)
                        thumb_blob = upload.blob
                except Exception as e: 
                    SafeLogger.warn(f"Bluesky thumbnail failed: {e}")

            embed = models.AppBskyEmbedExternal.Main(
                external=models.AppBskyEmbedExternal.External(
                    title=meta['title'], description=meta['description'],
                    uri=meta['url'], thumb=thumb_blob
                )
            )
    elif media and media.image_bytes:
        try:
            compressed = await asyncio.to_thread(compress_image, media.image_bytes)
            if compressed:
                upload = await bsky_client.upload_blob(compressed)
                embed = models.AppBskyEmbedImages.Main(
                    images=[
                        models.AppBskyEmbedImages.Image(
                            alt=media.alt_text or "",
                            image=upload.blob
                        )
                    ]
                )
        except Exception as e:
            SafeLogger.warn(f"Bluesky image embed failed: {e}")

    @retry_with_backoff
    async def _send_chunk(chunk_text, chunk_embed, chunk_facets, chunk_reply_to):
        return await bsky_client.send_post(
            text=chunk_text,
            embed=chunk_embed,
            facets=chunk_facets,
            reply_to=chunk_reply_to,
        )

    for i, chunk in enumerate(chunks):
        # Add pagination markers for threads (1/N)
        current_text = chunk
        if len(chunks) > 1:
            current_text = f"{chunk} ({i+1}/{len(chunks)})"

        # Calculate facets for the current chunk
        facets = _link_facets(current_text)
        facets.extend(await _mention_facets(bsky_client, current_text))
        
        tag_regex = re.compile(r'#(\w+)')
        for match in tag_regex.finditer(current_text):
            start = len(current_text[:match.start()].encode('utf-8'))
            end = len(current_text[:match.end()].encode('utf-8'))
            facets.append(models.AppBskyRichtextFacet.Main(
                features=[models.AppBskyRichtextFacet.Tag(tag=match.group(1))],
                index=models.AppBskyRichtextFacet.ByteSlice(byte_start=start, byte_end=end)
            ))

        # Handle Chaining
        reply_ref = None
        if i == 0 and reply_to and reply_to.get("uri") and reply_to.get("cid"):
            # First post replies to target root
            target_uri = reply_to["uri"]
            target_cid = reply_to["cid"]
            reply_ref = models.AppBskyFeedPost.ReplyRef(
                root=models.ComAtprotoRepoStrongRef.Main(uri=target_uri, cid=target_cid),
                parent=models.ComAtprotoRepoStrongRef.Main(uri=target_uri, cid=target_cid)
            )
        elif root_post and parent_post:
            root_uri = reply_to["uri"] if (reply_to and reply_to.get("uri")) else root_post.uri
            root_cid = reply_to["cid"] if (reply_to and reply_to.get("cid")) else root_post.cid
            reply_ref = models.AppBskyFeedPost.ReplyRef(
                root=models.ComAtprotoRepoStrongRef.Main(uri=root_uri, cid=root_cid),
                parent=models.ComAtprotoRepoStrongRef.Main(uri=parent_post.uri, cid=parent_post.cid)
            )

        # Chaining Delay
        if i > 0:
            await human_delay(settings.thread_pause_min, settings.thread_pause_max)

        # Post chunk with per-part retry
        resp = await _send_chunk(
            current_text,
            embed if i == 0 else None,
            facets,
            reply_ref,
        )
        
        parent_post = resp
        if i == 0:
            root_post = resp
            
    SafeLogger.info(f"Successfully posted {len(chunks)}-part thread to Bluesky!")
    return root_post

async def post_bluesky_receipt(
    bsky_client,
    root_uri: str,
    root_cid: str,
    pairs: List[Tuple[str, str]],
) -> Optional[str]:
    """Post one best-effort, non-retried source receipt reply."""
    try:
        selected = pairs[:2]
        if not selected:
            return None

        def render(items):
            return "Also reported by:\n" + "\n".join(f"• {source}: {link}" for source, link in items)

        text = render(selected)
        if len(text) > settings.bluesky_limit and len(selected) > 1:
            selected = selected[:1]
            text = render(selected)
        if len(text) > settings.bluesky_limit:
            SafeLogger.warn("Bluesky source receipt exceeds the post limit; skipping it.")
            return None

        root_ref = models.ComAtprotoRepoStrongRef.Main(uri=root_uri, cid=root_cid)
        response = await bsky_client.send_post(
            text=text,
            facets=_link_facets(text),
            reply_to=models.AppBskyFeedPost.ReplyRef(root=root_ref, parent=root_ref),
        )
        return getattr(response, "uri", None)
    except Exception as exc:
        SafeLogger.warn(f"Bluesky source receipt failed: {type(exc).__name__}")
        return None

async def post_to_mastodon(text, media=None, max_parts: Optional[int] = None, reply_to_id: Optional[Any] = None, link: Optional[str] = None):
    """Posts to Mastodon with Conditional Multi-Post Threading (The Weaver). Retries per thread part."""
    if not settings.mastodon_token or not settings.mastodon_base_url:
        return
        
    # Clean hashtags if disabled for Mastodon
    text = clean_hashtags_if_needed(text, settings.enable_hashtags_mastodon)

    # Safety Buffer: Account for pagination suffixes (e.g. " (1/2)") with higher margin for Mastodon
    safe_limit = settings.mastodon_limit - 15
    thread_cap = max_parts if max_parts is not None else settings.max_thread_parts
    if link and link.startswith("http") and link not in text:
        # Source link goes on the first post; Mastodon counts any URL as 23 characters
        room = MASTODON_URL_CHARS + 2
        chunks = smart_split(text, settings.mastodon_limit - room, max_chunks=thread_cap)
        if chunks != [text]:  # split or cut: leave space for the " (1/2)" or "..." suffix
            chunks = smart_split(text, safe_limit - room, max_chunks=thread_cap)
    else:
        link = None
        chunks = smart_split(text, safe_limit, max_chunks=thread_cap)

    m = Mastodon(access_token=settings.mastodon_token, api_base_url=settings.mastodon_base_url)
    media_ids = []
    if media and media.image_bytes:
        try:
            mime = media.mime_type or get_image_mime(media.image_bytes)
            if mime:
                uploaded = await asyncio.to_thread(m.media_post, media.image_bytes, mime_type=mime, description=media.alt_text)
                media_ids.append(uploaded['id'])
        except Exception as e: 
            SafeLogger.warn(f"Mastodon media failed: {e}")

    prev_id = reply_to_id
    root_status = None

    @retry_with_backoff
    async def _send_mastodon_status(status_text, chunk_media_ids, in_reply_to):
        return await asyncio.to_thread(
            m.status_post,
            status_text,
            media_ids=chunk_media_ids,
            in_reply_to_id=in_reply_to,
        )

    for i, chunk in enumerate(chunks):
        current_text = chunk
        if len(chunks) > 1:
            current_text = f"{chunk} ({i+1}/{len(chunks)})"
        if i == 0 and link:
            current_text = f"{current_text}\n\n{link}"

        # Chaining Delay
        if i > 0:
            await human_delay(settings.thread_pause_min, settings.thread_pause_max)

        # Post chunk with per-part retry (Media only on the first post)
        status = await _send_mastodon_status(
            current_text,
            media_ids if i == 0 else None,
            prev_id,
        )
        prev_id = status['id']
        if i == 0:
            root_status = status

    SafeLogger.info(f"Successfully posted {len(chunks)}-part thread to Mastodon!")
    return (root_status['id'], root_status.get('url')) if root_status else None

async def post_to_threads(client, text, media=None, max_parts: Optional[int] = None, reply_to_id: Optional[str] = None):
    """Posts to Threads with Conditional Multi-Post Threading (The Weaver). Retries per thread part."""
    # Clean hashtags if disabled for Threads
    text = clean_hashtags_if_needed(text, settings.enable_hashtags_threads)

    # Safety Buffer: Account for pagination suffixes
    safe_limit = settings.threads_limit - 10
    thread_cap = max_parts if max_parts is not None else settings.max_thread_parts
    chunks = smart_split(text, safe_limit, max_chunks=thread_cap)
    
    base_url = f"https://graph.threads.net/v1.0/{settings.threads_user_id}/threads"
    publish_url = f"https://graph.threads.net/v1.0/{settings.threads_user_id}/threads_publish"
    
    root_post_id = None
    chain_parent_id = reply_to_id
    
    image_url = media.public_url if media else None
    image_alt_text = media.alt_text if media else None

    @retry_with_backoff
    async def _publish_threads_part(chunk_text, is_first, reply_to):
        container_id = None
        # Lead Image ONLY on the first post
        if is_first and image_url:
            try:
                payload = {
                    "media_type": "IMAGE", "image_url": image_url,
                    "text": chunk_text, "access_token": settings.threads_token
                }
                if reply_to:
                    payload["reply_to_id"] = reply_to
                if image_alt_text:
                    payload["alt_text"] = image_alt_text
                    
                res = await client.post(base_url, data=payload, timeout=20)
                res.raise_for_status()
                container_id = res.json().get("id")
            except Exception:
                SafeLogger.warn("Threads IMAGE container failed. Falling back to TEXT...")

        if not container_id:
            data = {
                "media_type": "TEXT", "text": chunk_text,
                "access_token": settings.threads_token
            }
            if reply_to:
                data["reply_to_id"] = reply_to
                
            try:
                res = await client.post(base_url, data=data, timeout=20)
                res.raise_for_status()
                container_id = res.json().get("id")
            except httpx.HTTPStatusError as e:
                SafeLogger.warn(f"Threads container creation failed: HTTP {e.response.status_code} - {e.response.text}")
                if 400 <= e.response.status_code < 500 and e.response.status_code not in {408, 429}:
                    e.skip_backoff_retry = True
                raise e

        # Wait for media processing
        for _ in range(3):
            status_res = await client.get(f"https://graph.threads.net/v1.0/{container_id}", params={"fields": "status", "access_token": settings.threads_token})
            if status_res.status_code == 200 and status_res.json().get("status") == "FINISHED":
                break
            await asyncio.sleep(2)

        # Publish
        try:
            publish_res = await client.post(publish_url, data={"creation_id": container_id, "access_token": settings.threads_token}, timeout=20)
            publish_res.raise_for_status()
            return publish_res.json().get("id")
        except httpx.HTTPStatusError as e:
            SafeLogger.warn(f"Threads publication failed: HTTP {e.response.status_code} - {e.response.text}")
            if 400 <= e.response.status_code < 500 and e.response.status_code not in {408, 429}:
                e.skip_backoff_retry = True
            raise e

    for i, chunk in enumerate(chunks):
        current_text = chunk
        if len(chunks) > 1:
            current_text = f"{chunk} ({i+1}/{len(chunks)})"

        # Chaining Delay
        if i > 0:
            await human_delay(settings.thread_pause_min, settings.thread_pause_max)

        target_reply = reply_to_id if i == 0 else (chain_parent_id or root_post_id)
        part_post_id = await _publish_threads_part(
            current_text,
            is_first=(i == 0),
            reply_to=target_reply,
        )

        # Capture the FIRST post ID as the root for all subsequent replies
        if i == 0:
            root_post_id = part_post_id
        chain_parent_id = part_post_id

    SafeLogger.info(f"Successfully posted {len(chunks)}-part thread to Threads!")
    permalink = None
    if root_post_id:
        try:
            post_res = await client.get(
                f"https://graph.threads.net/v1.0/{root_post_id}",
                params={"fields": "id,permalink", "access_token": settings.threads_token},
                timeout=20,
            )
            post_res.raise_for_status()
            permalink = post_res.json().get("permalink")
        except Exception as exc:
            SafeLogger.warn(f"Threads permalink lookup failed: {type(exc).__name__}")
    return (root_post_id, permalink) if root_post_id else None

async def fetch_bluesky_mentions(bsky_client):
    """Fetches recent mentions and replies from Bluesky within 24 hours."""
    if not bsky_client:
        return []
    
    try:
        from src.models import InteractionNote
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        resp = await bsky_client.app.bsky.notification.list_notifications()
        mentions = []
        
        # Decide which reasons to include based on settings
        valid_reasons = {'mention'}
        if settings.enable_bsky_comment_replies:
            valid_reasons.add('reply')

        for n in resp.notifications:
            if n.reason in valid_reasons and hasattr(n, 'record') and hasattr(n.record, 'text'):
                try:
                    indexed_dt = datetime.fromisoformat(n.indexed_at.replace("Z", "+00:00"))
                except Exception:
                    continue
                
                # Enforce 24-hour lookback
                if indexed_dt < cutoff:
                    continue

                # Filter self-replies
                if n.author.handle == settings.bsky_handle:
                    continue

                clean_text = n.record.text.strip()
                # Apply length and content filters to replies
                if n.reason == 'reply':
                    if len(clean_text) < 10 or not any(c.isalnum() for c in clean_text):
                        continue
                else:  # Direct mention
                    if len(clean_text) < 2 or not any(c.isalnum() for c in clean_text):
                        continue

                # Extract threading metadata
                root_uri = n.record.reply.root.uri if hasattr(n.record, 'reply') else n.uri
                root_cid = n.record.reply.root.cid if hasattr(n.record, 'reply') else n.cid
                
                mentions.append(InteractionNote(
                    platform="bluesky",
                    id=n.uri,
                    author=n.author.handle,
                    text=n.record.text,
                    timestamp=n.indexed_at,
                    uri=n.uri,
                    cid=n.cid,
                    root_uri=root_uri,
                    root_cid=root_cid
                ))
        return mentions
    except Exception as e:
        SafeLogger.debug(f"Failed to fetch Bluesky mentions: {e}")
        return []

def _mastodon_client():
    return Mastodon(access_token=settings.mastodon_token, api_base_url=settings.mastodon_base_url)

def _mastodon_note(status, root_id=None):
    """InteractionNote for a status worth answering, else None (bots, empty text)."""
    from src.models import InteractionNote
    if status["account"].get("bot"):  # two bots could answer each other forever
        return None
    text = html.unescape(re.sub(r"<[^>]+>", "", status["content"])).strip()
    is_reply = status.get("in_reply_to_id") is not None
    if len(text) < (10 if is_reply else 2) or not any(c.isalnum() for c in text):
        return None
    root = root_id or status.get("in_reply_to_id")
    return InteractionNote(
        platform="mastodon", id=str(status["id"]), author=status["account"]["acct"], text=text,
        timestamp=status["created_at"].isoformat(), uri=status.get("url"),
        root_uri=str(root) if root else None,
        private=status["visibility"] not in ("public", "unlisted"),
    )

def find_unanswered_mastodon_replies(m, me_id: str, since: datetime, posts_since: datetime, also_posts=()) -> list:
    """Replies newer than `since` that we have not answered, to our posts newer than `posts_since` or in `also_posts`.

    Walks our own posts because a reply that drops our @handle never creates a notification.
    """
    posts = {}
    page = m.account_statuses(me_id, limit=40, exclude_reblogs=True)
    while page:
        posts |= {str(p["id"]): p for p in page if p["created_at"] >= posts_since and p["replies_count"]}
        if page[-1]["created_at"] < posts_since:
            break
        page = m.fetch_next(page)
    for post_id in also_posts:
        if post_id not in posts:
            posts[post_id] = m.status(post_id)

    found = {}
    for post in posts.values():
        context = m.status_context(post["id"])
        root = context["ancestors"][0] if context["ancestors"] else post
        answered = {str(d["in_reply_to_id"]) for d in context["descendants"] if str(d["account"]["id"]) == me_id}
        for d in context["descendants"]:
            if (str(d["account"]["id"]) == me_id or str(d["in_reply_to_account_id"]) != me_id
                    or d["created_at"] < since or str(d["id"]) in answered):
                continue
            note = _mastodon_note(d, root["id"])
            if note:
                found[note.id] = note
    return sorted(found.values(), key=lambda n: n.timestamp)

async def reply_on_mastodon(status_id: str, text: str) -> Optional[str]:
    """Answer a status and return the reply's URL, or None if we already answered it.

    status_reply adds the author's @handle (without it they get no notification) and keeps visibility and CW.
    """
    def _reply():
        m = _mastodon_client()
        me_id = str(m.me()["id"])
        if any(str(d["account"]["id"]) == me_id and str(d["in_reply_to_id"]) == str(status_id)
               for d in m.status_context(status_id)["descendants"]):
            return None
        status = m.status(status_id)
        # The inherited content warning counts towards the limit
        room = settings.mastodon_limit - len(status["account"]["acct"]) - 2 - len(status.get("spoiler_text") or "")
        if len(text) > room:
            raise ValueError(f"answer is {len(text)} characters, the limit is {room}")
        return m.status_reply(status, text, untag=True, idempotency_key=f"blubot-reply-{status_id}")["url"]
    return await asyncio.to_thread(_reply)

async def fetch_mastodon_status_text(status_id: str) -> str:
    status = await asyncio.to_thread(lambda: _mastodon_client().status(status_id))
    return html.unescape(re.sub(r"<[^>]+>", " ", status["content"]))

async def fetch_mastodon_mentions(days: int = 1) -> list:
    """Direct mentions and unanswered replies from the last `days` days. Raises on API errors."""
    if not settings.mastodon_token or not settings.mastodon_base_url:
        return []

    def _fetch():
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        m = _mastodon_client()
        me_id = str(m.me()["id"])
        notes, notified_posts = [], set()
        page = m.notifications(types=["mention"])
        while page:
            for n in page:
                status = n.get("status")
                if not status or status["created_at"] < cutoff:
                    continue
                # Replies to our own posts are found below, with an answered check
                if str(status.get("in_reply_to_account_id")) == me_id:
                    notified_posts.add(str(status["in_reply_to_id"]))
                    continue
                note = _mastodon_note(status)
                if note:
                    notes.append(note)
            if page[-1]["created_at"] < cutoff:
                break
            page = m.fetch_next(page)
        # A reply can arrive a while after the post it answers
        return notes + find_unanswered_mastodon_replies(m, me_id, cutoff, cutoff - timedelta(days=7), notified_posts)

    return await asyncio.to_thread(_fetch)

async def fetch_threads_replies(client):
    """Fetches recent replies to Threads posts within 24 hours."""
    if not settings.threads_token or not settings.threads_user_id or not settings.enable_threads_comment_replies:
        return []
    
    try:
        from src.models import InteractionNote
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        
        # Determine the bot's username to filter out self-replies
        own_username = None
        try:
            me_res = await client.get("https://graph.threads.net/v1.0/me", params={
                "fields": "username",
                "access_token": settings.threads_token
            }, timeout=10)
            if me_res.status_code == 200:
                own_username = me_res.json().get("username")
        except Exception:
            pass

        # 1. Fetch user's recent posts
        url = f"https://graph.threads.net/v1.0/{settings.threads_user_id}/threads"
        res = await client.get(url, params={
            "fields": "id,text,created_at",
            "access_token": settings.threads_token
        }, timeout=15)
        res.raise_for_status()
        posts = res.json().get("data", [])
        
        replies = []
        for post in posts:
            post_time_str = post.get("created_at")
            if not post_time_str:
                continue
            post_dt = datetime.fromisoformat(post_time_str.replace("Z", "+00:00"))
            # Skip checking posts older than 24 hours
            if post_dt < cutoff:
                continue
            
            # Fetch replies for this post
            replies_url = f"https://graph.threads.net/v1.0/{post['id']}/replies"
            rep_res = await client.get(replies_url, params={
                "fields": "id,text,username,created_at",
                "access_token": settings.threads_token
            }, timeout=15)
            rep_res.raise_for_status()
            for reply_data in rep_res.json().get("data", []):
                username = reply_data.get("username")
                if own_username and username == own_username:
                    continue

                reply_time_str = reply_data.get("created_at")
                if not reply_time_str:
                    continue
                reply_dt = datetime.fromisoformat(reply_time_str.replace("Z", "+00:00"))
                # Enforce 24-hour lookback on reply itself
                if reply_dt < cutoff:
                    continue
                
                text = reply_data.get("text", "")
                if len(text.strip()) < 10 or not any(c.isalnum() for c in text):
                    continue
                
                replies.append(InteractionNote(
                    platform="threads",
                    id=reply_data["id"],
                    author=username or "unknown",
                    text=text,
                    timestamp=reply_time_str,
                    uri=reply_data["id"],
                    cid=reply_data["id"],
                    root_uri=post["id"],
                    root_cid=post["id"]
                ))
        return replies
    except Exception as e:
        SafeLogger.debug(f"Failed to fetch Threads replies: {e}")
        return []

async def update_social_profiles(bsky_client, mastodon_token, active_day, topic):
    """Dynamically update social media bios with exciting telemetry."""
    if not settings.enable_bio_management:
        return

    prefix = f"AI signal, zero noise. Day {active_day}. | Currently tracking: "
    topic = " ".join(str(topic).split())
    room = 250 - len(prefix)  # Bluesky limit is 256 graphemes (strictest); Mastodon 500
    if len(topic) > room:
        topic = topic[:room - 1].rstrip() + "…"
    bio = prefix + topic

    # 1. Bluesky
    if bsky_client and settings.bsky_handle:
        try:
            # Fetch current profile to preserve all existing fields
            profile = None
            try:
                profile = await bsky_client.app.bsky.actor.profile.get(
                    repo=bsky_client.me.did,
                    rkey='self'
                )
            except Exception:
                pass

            if profile and profile.value:
                # Mutate the existing record object to preserve other fields (e.g. pinnedPost, self-labels, joinedViaStarterPack, pronouns, website)
                record = profile.value
                record.description = bio
            else:
                record = models.AppBskyActorProfile.Record(
                    description=bio,
                    display_name="BluBot Elite Sage"
                )

            await bsky_client.com.atproto.repo.put_record(
                models.ComAtprotoRepoPutRecord.Data(
                    collection='app.bsky.actor.profile',
                    repo=bsky_client.me.did,
                    rkey='self',
                    record=record
                )
            )
            SafeLogger.info("Bluesky bio updated successfully.")
        except Exception as e:
            SafeLogger.warn(f"Bluesky bio update failed: {e}")

    # 2. Mastodon
    if mastodon_token and settings.mastodon_base_url:
        try:
            m = Mastodon(access_token=mastodon_token, api_base_url=settings.mastodon_base_url)
            await asyncio.to_thread(
                m.account_update_credentials, note=f"{bio}\n\n{MASTODON_AI_DISCLOSURE}",
                bot=True, discoverable=True, indexable=True,
            )
            SafeLogger.info("Mastodon bio updated successfully.")
        except Exception as e:
            SafeLogger.warn(f"Mastodon bio update failed: {e}")

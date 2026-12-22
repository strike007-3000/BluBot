# Privacy Policy for BluBot

**Last Updated: November 3, 2026**

BluBot ("we", "our", or "the Bot") is an automated news curation and broadcasting tool. This Privacy Policy explains how the Bot handles data when you integrate it with third-party platforms, specifically Bluesky, Mastodon, Meta Threads, and Telegram.

## 1. Information We Collect

BluBot is designed to run in a self-hosted or automated environment (such as GitHub Actions).

* **Personal Data:** We do not collect, store, or harvest any personal data, profiles, or contact details of end users.
* **Credentials & Tokens:** Any access tokens, handles, or user IDs required to run the Bot (e.g., `BSKY_APP_PASSWORD`, `MASTODON_ACCESS_TOKEN`, `THREADS_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`) are stored securely as encrypted secrets in your own hosting platform (e.g., GitHub Secrets). The Bot never transmits these credentials to any party other than the official, respective platform API endpoints.
* **Interaction Metadata:** If the Interaction Engine is enabled, the Bot reads notifications and replies, including private Mastodon messages addressed to you (post IDs, author handles, and post text), from Bluesky, Mastodon, and Threads APIs solely to generate replies. Processed notification IDs are stored locally in `seen_interactions.json` (in your private repository) to prevent double-replies; no personal text is persisted.
* **Telegram Messages:** If the Telegram gateway is enabled, the Bot reads the most recent messages in your private Telegram bot conversation (up to the last 50 updates) to check for `/topic`, `/curate`, `/news`, `/watch`, `/unwatch`, `/watches`, and `/brief` commands and to receive approval decisions. All message processing is scoped to the single authorized `TELEGRAM_USER_ID`. Note: `/topic <keyword>`, `/news <headline> [url]`, `/brief <keyword>` commands, and text-regeneration feedback you send are forwarded to the Google Gemini API as part of the synthesis, editing, or briefing prompt. A `/topic`, `/curate` or `/news` request is written to `pending_topic.json` when approval fails or times out, or when you send it while another draft is awaiting approval, so it can run on the next run; the file is deleted once consumed. `/news` URLs are fetched (SSRF-validated) to read the page title and description. `/watch` topic strings are stored locally in `seen_articles.json` under the `watch_topics` key. No Telegram message content beyond watchlist entries and pending topic requests is stored locally or transmitted to any other party.

## 2. How We Use Data

The Bot accesses platform APIs solely to:

* Publish curated AI news summaries (posts) to your authorized Bluesky, Mastodon, and Threads accounts.
* Fetch recent mentions or replies to your posts (if explicitly enabled) for the sole purpose of generating contextual responses.
* Update your social media profile bios (if explicitly enabled) with automated bot telemetry (active day count and current topic).
* Send draft previews to your Telegram chat for manual approval and receive approval/rejection/edit decisions before publishing.
* Forward Mastodon replies and mentions (author handle, text, link), including private messages, to your Telegram chat so you can answer them.

## 3. Data Sharing and Third Parties

* **No Sale:** We do not sell or trade data. Content is transmitted only to the configured platform and AI APIs described below.
* **Platform APIs:** Your data is processed directly via each platform's official API:
  - Bluesky AT Protocol in accordance with Bluesky's [Terms of Service](https://bsky.social/about/support/tos).
  - Mastodon API in accordance with your instance's terms of service.
  - Meta Threads API in accordance with [Meta Developer Policies](https://developers.facebook.com/policy/).
  - Telegram Bot API in accordance with Telegram's [Privacy Policy](https://telegram.org/privacy).
  - Public, unauthenticated Bluesky AppView endpoints (post metrics and reply threads, for 7-day engagement stats), the Hugging Face Hub API, and the GitHub REST/Search API (for trending sources). Only public post URIs and search terms are sent.
* **AI services:** The following content is sent to the Google Gemini API as part of normal operation:
  - Curated news article titles and summaries (for synthesis).
  - Images and their article or topic context (for alt-text generation via Gemini Vision).
  - `/topic` and `/news` text (plus the fetched title, description and article text of a `/news` URL) and text-regeneration feedback from Telegram (when those features are used).
  - When the Interaction Engine is enabled (`ENABLE_INTERACTIONS=true`, default), social mention and reply text — including the author's handle and post content — is sent to Gemini to generate a contextual reply, together with the title, summary, and URL of the Bot's own published post being replied to. Private Mastodon messages (followers-only or direct) are never sent to Gemini.

  When generated images are needed, image prompts are sent to **Cloudflare Workers AI** by default. If that request fails or is unavailable, the same prompt may be sent to **Hugging Face**. Selecting `IMAGE_PROVIDER=nvidia` sends image prompts to NVIDIA NIM; selecting `IMAGE_PROVIDER=imagen` sends them to Google Gemini. Refer to [Google's Privacy Policy](https://policies.google.com/privacy), [Cloudflare's Privacy Policy](https://www.cloudflare.com/privacypolicy/), [Hugging Face's Privacy Policy](https://huggingface.co/privacy), and [NVIDIA's Privacy Policy](https://www.nvidia.com/en-us/about-nvidia/privacy-policy/) for details on how they handle API request data.

## 4. Data Retention

BluBot operates in a near-stateless environment. It does not run a persistent database for personal information. The only local state persisted is:

* **`seen_articles.json`**: Public news article URLs and source publication timestamps (to prevent duplicate posts and preserve article age), plus editorial metadata (last dialect, topic history, watchlist topics). Capped at the last 500 links, 20 recent topics, and 10 watchlist entries.
* **`seen_interactions.json`**: Social media post/notification IDs of processed interactions, to prevent double-replies. No personal text is stored.
* **`bluesky_session.txt`**: A Bluesky session token for session resumption, stored in your private repository.
* **`pending_topic.json`**: A user-supplied `/topic`, `/curate` or `/news` request (including text sent during an active approval) awaiting the next run, deleted once consumed.
* **`published_posts` ledger (in `seen_articles.json` / Gist)**: Public story URLs, titles, supporting links, platform post IDs and timestamps, capped at 500 entries; used for the public archive.
* **`broken_feeds.json`**: Health status of RSS feeds (URLs and failure counts). No personal data.

All state files reside exclusively in your private repository or GitHub Gist and are never transmitted to the bot author.

## 5. Revoking Access

You can revoke BluBot's access to any platform at any time by:

1. Removing the relevant credentials from your hosting environment (GitHub Secrets or `.env` file).
2. Revoking the application's OAuth token / App Password directly in the platform's account settings (e.g., Bluesky App Passwords, Mastodon Apps, Threads Website Permissions, Telegram BotFather `/revoke`).

## 6. Contact & Support

If you have any questions about this Privacy Policy, please open an issue in the public GitHub repository where this bot is hosted.

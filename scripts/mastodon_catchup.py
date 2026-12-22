#!/usr/bin/env python3
"""One-time catch-up: send Telegram alerts for unanswered Mastodon replies from the last N days."""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.mastodon_replies import process_replies
from src.settings import settings

MAX_DAYS = 90


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30, help=f"How far back to look, 1-{MAX_DAYS}")
    days = parser.parse_args().days
    if not 1 <= days <= MAX_DAYS:
        parser.error(f"--days must be 1-{MAX_DAYS}")
    if not (settings.mastodon_token and settings.mastodon_base_url and settings.telegram_bot_token and settings.telegram_user_id):
        parser.error("Mastodon and Telegram credentials are required")
    print(f"{asyncio.run(process_replies(days, catchup=True, limit=50))} alerts sent to Telegram.")


if __name__ == "__main__":
    main()

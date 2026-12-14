"""LinkedIn mention alerts for Zenskar's Finance Exchange -> Slack #engagement-alerts.

Each run makes ONE Apify call (harvestapi/linkedin-post-search, no cookies, no
LinkedIn login) for posts published since the previous run, drops posts already
alerted on, and posts each new mention to Slack via an incoming webhook.

Usage:
    python3 linkedin_mentions.py              # one run
    python3 linkedin_mentions.py --every 15   # run every 15 min until Ctrl+C
    python3 linkedin_mentions.py --dry-run    # print alerts instead of posting

Cost (Apify free plan, checked 2026-10-15): $0.002 per post returned,
$0.001 per query that returns nothing, $0.00005 per actor start. Keeping all
keywords in one query and only asking for posts since the last run keeps a
quiet 15-min run at ~$0.001.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
CONFIG_FILE = HERE / "config.json"
ACTOR_ID = "harvestapi~linkedin-post-search"


def load_env():
    env_file = HERE / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def load_json(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def http_json(url, payload, headers=None, timeout=330):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode()
        return json.loads(body) if body.strip().startswith(("[", "{")) else body


def search_posts(cfg, since):
    token = os.environ.get("APIFY_API_TOKEN")
    if not token:
        sys.exit("APIFY_API_TOKEN missing from .env")
    payload = {
        "searchQueries": [cfg["search_query"]],
        "maxPosts": cfg["max_posts_per_run"],
        "postedLimitDate": since.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "sortBy": "date",
    }
    url = f"https://api.apify.com/v2/acts/{ACTOR_ID}/run-sync-get-dataset-items?timeout=300"
    items = http_json(url, payload, {"Authorization": f"Bearer {token}"})
    return [i for i in items if isinstance(i, dict) and i.get("type") == "post"]


def is_relevant(post, cfg):
    text = (post.get("content") or "").lower().replace("’", "'")
    return any(k.lower() in text for k in cfg["must_contain_any"])


def slack_blocks(post):
    author = post.get("author") or {}
    eng = post.get("engagement") or {}
    posted = (post.get("postedAt") or {}).get("date", "")
    try:
        posted = datetime.fromisoformat(posted.replace("Z", "+00:00")).astimezone().strftime("%b %d, %I:%M %p")
    except ValueError:
        pass
    content = (post.get("content") or "").strip()
    snippet = content[:500] + ("..." if len(content) > 500 else "")
    name = author.get("name") or "Unknown"
    author_url = (author.get("linkedinUrl") or "").split("?")[0]
    headline = author.get("info") or ""
    url = post.get("linkedinUrl") or post.get("shareLinkedinUrl") or ""
    quoted = "\n".join("> " + line for line in snippet.splitlines() if line.strip())
    return {
        "text": f"New LinkedIn mention of Finance Exchange by {name}",
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text":
                f":loudspeaker: *New Finance Exchange mention* by <{author_url}|{name}>"
                + (f"\n_{headline}_" if headline else "")}},
            {"type": "section", "text": {"type": "mrkdwn", "text": quoted or "_(no text)_"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text":
                f":clock3: {posted}  |  :thumbsup: {eng.get('likes', 0)}  "
                f":speech_balloon: {eng.get('comments', 0)}  :repeat: {eng.get('shares', 0)}"}]},
            {"type": "actions", "elements": [{"type": "button", "style": "primary",
                "text": {"type": "plain_text", "text": "Open on LinkedIn"}, "url": url}]},
        ],
    }


def send_to_slack(message, dry_run):
    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if dry_run or not webhook:
        log("DRY RUN alert:\n" + json.dumps(message["blocks"][:2], indent=1, ensure_ascii=False))
        return True
    try:
        http_json(webhook, message, timeout=30)
        return True
    except urllib.error.URLError as e:
        log(f"Slack post failed: {e}")
        return False


def run_once(cfg, dry_run):
    state = load_json(STATE_FILE, {"last_run": None, "seen_ids": []})
    seen = set(state["seen_ids"])
    now = datetime.now(timezone.utc)
    if state["last_run"]:
        last = datetime.fromisoformat(state["last_run"])
        # Overlap catches posts LinkedIn indexes a few minutes late; seen_ids stops repeats.
        since = last - timedelta(minutes=cfg["overlap_minutes"])
    else:
        since = now - timedelta(hours=cfg["first_run_lookback_hours"])

    try:
        posts = search_posts(cfg, since)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        # last_run is left unchanged so the next run covers this window.
        log(f"Apify call failed, will retry next run: {e}")
        return

    new = [p for p in posts if p.get("id") not in seen and is_relevant(p, cfg)]
    new.sort(key=lambda p: (p.get("postedAt") or {}).get("timestamp", 0))
    sent = 0
    for post in new:
        if send_to_slack(slack_blocks(post), dry_run):
            seen.add(post["id"])
            sent += 1
    log(f"Fetched {len(posts)} posts since {since:%H:%M} UTC, {len(new)} new, {sent} alerted"
        f" (est. Apify cost ${0.002 * len(posts) or 0.001:.3f})")

    if not dry_run:
        STATE_FILE.write_text(json.dumps(
            {"last_run": now.isoformat(), "seen_ids": sorted(seen)}, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--every", type=float, help="repeat every N minutes until Ctrl+C")
    ap.add_argument("--dry-run", action="store_true", help="print alerts, don't post or save state")
    args = ap.parse_args()

    load_env()
    cfg = load_json(CONFIG_FILE, None)
    if cfg is None:
        sys.exit(f"Missing {CONFIG_FILE}")
    if not args.dry_run and not os.environ.get("SLACK_WEBHOOK_URL"):
        log("SLACK_WEBHOOK_URL not set -- running as dry run.")
        args.dry_run = True

    while True:
        run_once(cfg, args.dry_run)
        if not args.every:
            break
        log(f"Next run in {args.every:g} min (Ctrl+C to stop)")
        time.sleep(args.every * 60)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped.")

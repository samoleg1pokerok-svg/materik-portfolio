"""Incremental, read-only Telegram Bot API collector for the public portfolio."""
import copy
import json
import os
import re
import subprocess
import sys
import unicodedata
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

CHAT = -1004459302045
USER = "MaterikAI"
SOURCE = "Telegram Bot API sync"
CAT = Path("telegram-portfolio.json")
FEED = Path("portfolio-feed.json")

def api(method, **params):
    token = os.environ.get("TELEGRAM_PORTFOLIO_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Missing TELEGRAM_PORTFOLIO_BOT_TOKEN")
    try:
        req = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/" + method,
            data=json.dumps(params).encode(), headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.load(response)
    except Exception:
        raise RuntimeError("Telegram API request failed: " + method) from None
    if not result.get("ok"):
        raise RuntimeError("Telegram API rejected: " + method)
    return result["result"]

def norm(s):
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", str(s or "")).casefold().replace("ё", "е")))

def kind_of(m):
    if m.get("video"):
        return "video", m["video"].get("duration")
    if m.get("photo"):
        return "photo", None
    mime = (m.get("document") or {}).get("mime_type", "")
    if mime.startswith("video/"):
        return "video", None
    if mime.startswith("image/") and mime != "image/gif":
        return "photo", None
    return None, None

def reconcile(data, projects, updates, owners):
    rows = data["messages"]
    ids = {m["message_id"] for m in rows}
    assert len(ids) == len(rows), "Existing catalog contains duplicate message IDs"
    topics = data["categories"]
    for event in updates:
        m = event.get("message") or {}
        if m.get("chat", {}).get("id") != CHAT:
            continue
        sender_chat = (m.get("sender_chat") or {}).get("id")
        sender = m.get("from") or {}
        if sender_chat != CHAT and (sender.get("id") not in owners or sender.get("is_bot")):
            continue
        mid = m.get("message_id")
        if not isinstance(mid, int) or mid in ids:
            continue
        kind, duration = kind_of(m)
        if not kind:
            continue
        caption = (m.get("caption") or "").strip()
        first = next((s.strip() for s in caption.splitlines() if s.strip()), "")
        first = re.sub(r"^[🎬🎥📸🖼️\s]+", "", first).strip()[:180]
        topic = m.get("message_thread_id") if m.get("is_topic_message") else None
        row = dict(message_id=mid, title=first or f"Публикация {mid}",
                   topic_id=topic, topic=topics.get(str(topic)),
                   media_type=kind, duration_seconds=duration,
                   telegram_url=f"https://t.me/{USER}/{mid}",
                   link_verified=False, link_status="generated_short_link_not_individually_verified",
                   source=SOURCE, mapping_status="needs_review", recommended_for_replies=False,
                   review_note="Manual review required until a unique exact title match is found.")
        if topic:
            row["telegram_topic_url"] = f"https://t.me/{USER}/{topic}/{mid}"
        if not first:
            row["missing_caption"] = True
        if m.get("media_group_id"):
            row["media_group_id"] = m["media_group_id"]
        rows.append(row)
        ids.add(mid)
    # Retry new, unresolved records if the website mirror is updated later.
    # Do not rewrite original export entries or manually excluded records.
    for row in rows:
        if (row.get("source") != SOURCE or row.get("mapping_status") != "needs_review"
            or row.get("exclude_from_replies") or row.get("missing_caption")):
            continue
        title = norm(row["title"])
        matches = [p for p in projects if title and norm(p.get("title")) == title
                   and str(p.get("url", "")).startswith("https://materik-ai.ru/portfolio/")]
        if len(matches) != 1:
            continue
        p = matches[0]
        other = [r for r in rows if r["message_id"] != row["message_id"]]
        row.update(portfolio_title=p["title"], portfolio_url=p["url"], mapping_status="matched_exact_title")
        if any((r.get("exclude_from_replies") or
                (r.get("recommended_for_replies") is False and r.get("source") != SOURCE))
               and (r.get("portfolio_url") == p["url"] or norm(r.get("title")) == title) for r in other):
            row.update(exclude_from_replies=True, recommended_for_replies=False,
                       exclusion_reason="Matching existing work is excluded; manual review required.")
        elif any(r.get("portfolio_url") == p["url"] for r in other):
            row["review_note"] = "Duplicate of an existing work; manual review required."
        elif str(row.get("topic_id")) not in topics:
            row["review_note"] = "Unknown or general forum topic; manual review required."
        else:
            row["recommended_for_replies"] = True
            row.pop("review_note", None)

def git(*args):
    subprocess.run(["git", *args], check=True)

def persist(data, original, feed):
    if data == original:
        return
    rows = data["messages"]
    data["generated_at"] = datetime.now(timezone.utc).isoformat()
    data["website_feed_updated_at"] = feed.get("updatedAt")
    data.setdefault("stats", {}).update(
        total=len(rows), mapped=sum(m.get("mapping_status") != "needs_review" for m in rows),
        needs_review=sum(m.get("mapping_status") == "needs_review" for m in rows),
        video=sum(m.get("media_type") == "video" for m in rows),
        photo=sum(m.get("media_type") == "photo" for m in rows))
    CAT.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    git("config", "user.name", "github-actions[bot]")
    git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    git("add", str(CAT))
    git("commit", "-m", "Sync public Telegram portfolio")
    # Only acknowledge updates after successful push. A concurrent Git push
    # can fail; then the next run will receive the unacknowledged updates again.
    git("push", "origin", "HEAD:main")

def main():
    chat = api("getChat", chat_id="@" + USER)
    if chat.get("id") != CHAT or chat.get("username", "").casefold() != USER.casefold():
        raise RuntimeError("Unexpected group identity; stopping.")
    owners = {r["user"]["id"] for r in api("getChatAdministrators", chat_id=CHAT)
              if r.get("status") == "creator"}
    if not owners:
        raise RuntimeError("Cannot verify group owner.")
    me = api("getMe")
    member = api("getChatMember", chat_id=CHAT, user_id=me["id"])
    if member.get("status") not in ("member", "administrator"):
        raise RuntimeError("Add the bot to the portfolio group first.")
    if member.get("status") == "member" and not me.get("can_read_all_group_messages"):
        raise RuntimeError("Disable bot group privacy and re-add the bot.")
    data = json.loads(CAT.read_text(encoding="utf-8"))
    feed = json.loads(FEED.read_text(encoding="utf-8"))
    if data.get("telegram_group") != "@" + USER or feed.get("site") != "MATERIK":
        raise RuntimeError("Unexpected catalog identity.")
    params = dict(limit=100, timeout=0, allowed_updates=["message"])
    updates = api("getUpdates", **params)
    for _ in range(10):
        old = copy.deepcopy(data)
        reconcile(data, feed["projects"], updates, owners)
        persist(data, old, feed)
        if not updates:
            print("Telegram sync complete; entries:", len(data["messages"]))
            return
        updates = api("getUpdates", offset=max(u["update_id"] for u in updates)+1, **params)
    if updates:
        raise RuntimeError("More pending events; rerun to finish.")
    print("Telegram sync complete; entries:", len(data["messages"]))

def self_test():
    p = {"title":"Новый мультфильм","url":"https://materik-ai.ru/portfolio/new/"}
    q = {"title":"Старая работа","url":"https://materik-ai.ru/portfolio/old/"}
    old = {"message_id":110, "title":"Старая работа", "portfolio_url":q["url"],
           "exclude_from_replies":True, "link_verified":True}
    data = {"messages":[copy.deepcopy(old)], "categories":{"137":"На заказ"}}
    def event(i, title, sender=42, chat=CHAT):
        return {"update_id":i, "message":{"chat":{"id":chat}, "from":{"id":sender},
                "message_id":i, "caption":title, "is_topic_message":True,
                "message_thread_id":137, "video":{"duration":12}}}
    events = [event(141,"🎬 Новый мультфильм\nОписание"), event(142,"Старая работа"),
              event(143,"Без соответствия"), event(144,"Чужой пост",sender=2),
              event(145,"Другой чат",chat=123)]
    reconcile(data,[p,q],events,{42})
    assert data["messages"][0] == old
    assert len(data["messages"]) == 4
    a,b,c = data["messages"][1:]
    assert a["recommended_for_replies"] and not a["link_verified"] and a["portfolio_url"] == p["url"]
    assert b["exclude_from_replies"] and not b["recommended_for_replies"]
    assert c["mapping_status"] == "needs_review" and not c["recommended_for_replies"]
    snapshot = copy.deepcopy(data)
    reconcile(data,[p,q],events,{42})
    assert data == snapshot
    print("Self-test passed")

if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        main()

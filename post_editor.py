import os
import re
import json
import html
import asyncio
import logging
import httpx
from typing import List, Dict, Optional, Tuple
from telegram import MessageEntity
from telegram.error import BadRequest, RetryAfter, TelegramError

logger = logging.getLogger("PostEditor")

TRACKED_POSTS_FILE = os.path.join(os.path.dirname(__file__), "tracked_posts.json")
MAX_TRACKED_PER_CHANNEL = 300

PRIVATE_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me)/c/(\d+)/(\d+)(?:[^\s]*)?", re.IGNORECASE)
PUBLIC_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})/(\d+)(?:[^\s]*)?", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def load_tracked_posts() -> Dict[str, List[int]]:
    if not os.path.exists(TRACKED_POSTS_FILE):
        return {}
    try:
        with open(TRACKED_POSTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def record_tracked_post(chat_id, message_id: int):
    if chat_id is None or not message_id:
        return
    key = str(chat_id).strip()
    data = load_tracked_posts()
    ids = data.get(key, [])
    mid = int(message_id)
    if mid not in ids:
        ids.append(mid)
        if len(ids) > MAX_TRACKED_PER_CHANNEL:
            ids = ids[-MAX_TRACKED_PER_CHANNEL:]
        data[key] = ids
        try:
            with open(TRACKED_POSTS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except Exception as e:
            logger.warning(f"Could not save tracked_posts.json: {e}")


def utf16_len(text: str) -> int:
    """Returns exact length of string in UTF-16 code units (Telegram entity coordinate space)."""
    return len(text.encode("utf-16-le")) // 2


def parse_telegram_post_links(raw_text: str) -> List[Dict]:
    """
    Extracts Telegram post references from text containing one or more t.me links.
    Supports both public (https://t.me/username/123) and private (https://t.me/c/123456/78) links.
    """
    if not raw_text:
        return []

    matches: List[Tuple[int, Dict]] = []

    for m in PRIVATE_LINK_RE.finditer(raw_text):
        chat_num, msg_id = m.group(1), int(m.group(2))
        matches.append((m.start(), {
            "chat_id": f"-100{chat_num}",
            "message_id": msg_id,
            "url": m.group(0).rstrip(".,);"),
            "label": f"-100{chat_num}/{msg_id}"
        }))

    for m in PUBLIC_LINK_RE.finditer(raw_text):
        username = m.group(1)
        if username.lower() == "c":
            continue
        msg_id = int(m.group(2))
        matches.append((m.start(), {
            "chat_id": f"@{username}",
            "message_id": msg_id,
            "url": m.group(0).rstrip(".,);"),
            "label": f"@{username}/{msg_id}"
        }))

    matches.sort(key=lambda item: item[0])

    seen = set()
    results = []
    for _, item in matches:
        key = (str(item["chat_id"]).lower(), item["message_id"])
        if key not in seen:
            seen.add(key)
            results.append(item)
    return results


def _entity_to_dict(ent) -> dict:
    if isinstance(ent, dict):
        return dict(ent)
    data = {
        "type": ent.type,
        "offset": ent.offset,
        "length": ent.length,
    }
    if getattr(ent, "url", None):
        data["url"] = ent.url
    if getattr(ent, "user", None):
        data["user"] = ent.user
    if getattr(ent, "language", None):
        data["language"] = ent.language
    if getattr(ent, "custom_emoji_id", None):
        data["custom_emoji_id"] = ent.custom_emoji_id
    return data


def _dict_to_entity(data: dict) -> MessageEntity:
    kwargs = {
        "type": data["type"],
        "offset": data["offset"],
        "length": data["length"],
    }
    for opt in ("url", "user", "language", "custom_emoji_id"):
        if data.get(opt) is not None:
            kwargs[opt] = data[opt]
    return MessageEntity(**kwargs)


def extract_urls_from_snapshot(text: str, entities: Optional[List] = None) -> List[str]:
    """Extracts unique URLs from visible text and hidden Telegram text_link entities."""
    urls: List[str] = []
    seen = set()

    for m in URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,);")
        if u not in seen:
            seen.add(u)
            urls.append(u)

    for ent in entities or []:
        d = _entity_to_dict(ent)
        u = d.get("url")
        if u and u not in seen:
            seen.add(u)
            urls.append(u)

    return urls


def replace_with_entities(
    text: str,
    entities: Optional[List],
    old_str: str,
    new_str: str
) -> Tuple[str, Optional[List[MessageEntity]], bool]:
    """
    Replaces `old_str` with `new_str` in text and hidden text_link entity URLs,
    keeping UTF-16 entity offsets and lengths aligned across emojis and Unicode text.
    Returns: (updated_text, updated_entities, changed)
    """
    if not old_str:
        return text, None, False

    ent_dicts = [_entity_to_dict(e) for e in (entities or [])]
    changed = False

    # Update hidden text_link URLs
    for d in ent_dicts:
        if d.get("type") == "text_link" and d.get("url") and old_str in d["url"]:
            d["url"] = d["url"].replace(old_str, new_str)
            changed = True

    # Replace visible occurrences sequentially, adjusting UTF-16 entity offsets
    current = text or ""
    search_pos = 0
    while True:
        idx = current.find(old_str, search_pos)
        if idx == -1:
            break

        changed = True
        start_u16 = utf16_len(current[:idx])
        old_u16 = utf16_len(old_str)
        new_u16 = utf16_len(new_str)
        end_u16 = start_u16 + old_u16
        delta = new_u16 - old_u16

        current = current[:idx] + new_str + current[idx + len(old_str):]
        search_pos = idx + len(new_str)

        updated_ents = []
        for d in ent_dicts:
            off = d["offset"]
            length = d["length"]
            ent_end = off + length

            if off >= end_u16:
                d["offset"] = off + delta
                updated_ents.append(d)
            elif off <= start_u16 and ent_end >= end_u16:
                new_len = length + delta
                if new_len > 0:
                    d["length"] = new_len
                    updated_ents.append(d)
            elif ent_end <= start_u16:
                updated_ents.append(d)
            else:
                # Partial overlap with replaced slice: drop corrupted entity cleanly
                continue
        ent_dicts = updated_ents

    if not ent_dicts:
        return current, None, changed

    try:
        return current, [_dict_to_entity(d) for d in ent_dicts], changed
    except Exception:
        return current, None, changed


async def fetch_post_snapshot(bot, admin_chat_id: int, chat_id: str, message_id: int) -> Dict:
    """
    Reads an existing channel message's content, media flag, entities, and URLs
    by temporarily forwarding it to the admin chat and immediately deleting the copy.
    """
    fwd = None
    try:
        fwd = await bot.forward_message(
            chat_id=admin_chat_id,
            from_chat_id=chat_id,
            message_id=message_id,
            disable_notification=True
        )
        is_media = bool(
            fwd.photo or fwd.video or fwd.document or fwd.animation or fwd.audio or fwd.voice
        )
        text = (fwd.caption if is_media else fwd.text) or ""
        entities = list(fwd.caption_entities if is_media else fwd.entities) or []
        urls = extract_urls_from_snapshot(text, entities)
        return {
            "ok": True,
            "is_media": is_media,
            "text": text,
            "entities": entities,
            "urls": urls,
        }
    except TelegramError as e:
        return {"ok": False, "error": str(e)}
    finally:
        if fwd is not None:
            try:
                await bot.delete_message(chat_id=admin_chat_id, message_id=fwd.message_id)
            except Exception:
                pass


async def apply_post_edit(
    bot,
    chat_id: str,
    message_id: int,
    new_text: str,
    is_media: Optional[bool] = None,
    entities: Optional[List[MessageEntity]] = None,
    parse_mode: Optional[str] = None
) -> Tuple[bool, str]:
    """
    Edits a live Telegram channel post (supports both text messages and media captions).
    Returns: (success, status_note)
    """
    async def _edit_text():
        kwargs = {"chat_id": chat_id, "message_id": message_id, "text": new_text}
        if entities:
            kwargs["entities"] = entities
        elif parse_mode:
            kwargs["parse_mode"] = parse_mode
        try:
            await bot.edit_message_text(**kwargs)
        except BadRequest as e:
            msg_lower = str(e).lower()
            if "not modified" in msg_lower:
                return "unchanged"
            if (entities or parse_mode) and ("parse" in msg_lower or "entit" in msg_lower):
                await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=new_text)
                return "updated"
            raise
        return "updated"

    async def _edit_caption():
        kwargs = {"chat_id": chat_id, "message_id": message_id, "caption": new_text}
        if entities:
            kwargs["caption_entities"] = entities
        elif parse_mode:
            kwargs["parse_mode"] = parse_mode
        try:
            await bot.edit_message_caption(**kwargs)
        except BadRequest as e:
            msg_lower = str(e).lower()
            if "not modified" in msg_lower:
                return "unchanged"
            if (entities or parse_mode) and ("parse" in msg_lower or "entit" in msg_lower):
                await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=new_text)
                return "updated"
            raise
        return "updated"

    for attempt in range(2):
        try:
            if is_media is True:
                status = await _edit_caption()
                return True, status
            elif is_media is False:
                status = await _edit_text()
                return True, status
            else:
                try:
                    status = await _edit_text()
                    return True, status
                except BadRequest as e:
                    err_l = str(e).lower()
                    if "no text" in err_l or "caption" in err_l or "not a text" in err_l:
                        status = await _edit_caption()
                        return True, status
                    raise
        except RetryAfter as e:
            if attempt == 0:
                await asyncio.sleep(float(e.retry_after) + 1.0)
                continue
            return False, f"Rate limited: retry after {e.retry_after}s"
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return True, "unchanged"
            return False, str(e)
        except TelegramError as e:
            return False, str(e)
    return False, "Edit failed"


async def scan_public_channel_html(username: str, old_link: str, max_pages: int = 15) -> List[int]:
    """
    Scans public Telegram channel web preview pages (t.me/s/<username>)
    and returns message_ids whose HTML chunk contains `old_link`.
    """
    if not username or not old_link:
        return []

    uname = username.lstrip("@")
    matched_ids: List[int] = []
    before: Optional[int] = None
    post_re = re.compile(rf'data-post="{re.escape(uname)}/(\d+)"', re.IGNORECASE)

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        for _ in range(max_pages):
            url = f"https://t.me/s/{uname}" + (f"?before={before}" if before else "")
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    break
            except Exception as e:
                logger.warning(f"Public scan error for @{uname}: {e}")
                break

            chunks = re.split(r'(?=<div class="tgme_widget_message_wrap\b)', resp.text)
            page_ids: List[int] = []
            for chunk in chunks:
                m = post_re.search(chunk)
                if not m:
                    continue
                mid = int(m.group(1))
                page_ids.append(mid)
                if old_link in html.unescape(chunk):
                    matched_ids.append(mid)

            if not page_ids:
                break
            oldest = min(page_ids)
            if before == oldest or oldest <= 1:
                break
            before = oldest

    return sorted(list(set(matched_ids)))


def _format_post_link(chat_id: str, username: Optional[str], message_id: int) -> str:
    if username:
        return f"https://t.me/{username}/{message_id}"
    cid = str(chat_id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return f"{cid}/{message_id}"


async def discover_and_replace_link_across_channels(
    bot,
    config: dict,
    admin_chat_id: int,
    old_link: str,
    new_link: str,
    max_pages: int = 15
) -> Dict:
    """
    Finds every post across configured channels containing `old_link` (via public web preview,
    pinned messages, and tracked_posts.json) and replaces it with `new_link`.
    """
    tracked = load_tracked_posts()
    channels = config.get("channels", [])

    candidates: List[Dict] = []
    seen = set()
    channels_scanned = 0

    for ch in channels:
        cid = str(ch.get("channel_id", "")).strip()
        if not cid:
            continue
        channels_scanned += 1
        username = cid[1:] if cid.startswith("@") else None
        pinned_id = None

        try:
            chat_info = await bot.get_chat(cid)
            if getattr(chat_info, "username", None):
                username = chat_info.username
            if getattr(chat_info, "pinned_message", None):
                pinned_id = chat_info.pinned_message.message_id
        except Exception as e:
            logger.warning(f"get_chat failed for {cid}: {e}")

        candidate_ids = set()
        if username:
            for mid in await scan_public_channel_html(username, old_link, max_pages=max_pages):
                candidate_ids.add(mid)
        if pinned_id:
            candidate_ids.add(int(pinned_id))

        for k in (cid, f"@{username}" if username else ""):
            if k and k in tracked:
                for mid in tracked[k]:
                    candidate_ids.add(int(mid))

        for mid in sorted(candidate_ids, reverse=True):
            dedup_key = (cid.lower(), mid)
            if dedup_key not in seen:
                seen.add(dedup_key)
                candidates.append({
                    "chat_id": cid,
                    "username": username,
                    "message_id": mid,
                    "url": _format_post_link(cid, username, mid),
                    "label": f"@{username}/{mid}" if username else f"{cid}/{mid}"
                })

    updated, unchanged, skipped, failed = 0, 0, 0, 0
    details: List[str] = []

    for item in candidates:
        snap = await fetch_post_snapshot(bot, admin_chat_id, item["chat_id"], item["message_id"])
        if not snap.get("ok"):
            # Skip silently if old tracked/pinned ID couldn't be read unless public scan matched it
            continue

        new_text, new_entities, changed = replace_with_entities(
            snap["text"], snap["entities"], old_link, new_link
        )
        if not changed:
            skipped += 1
            continue

        ok, note = await apply_post_edit(
            bot,
            item["chat_id"],
            item["message_id"],
            new_text,
            is_media=snap["is_media"],
            entities=new_entities
        )
        if ok:
            record_tracked_post(item["chat_id"], item["message_id"])
            if note == "unchanged":
                unchanged += 1
                details.append(f"⏭️ {item['url']} (already same)")
            else:
                updated += 1
                details.append(f"✅ {item['url']}")
        else:
            failed += 1
            details.append(f"❌ {item['url']}: {note}")

        await asyncio.sleep(0.35)

    return {
        "channels_scanned": channels_scanned,
        "candidates_checked": len(candidates),
        "updated": updated,
        "unchanged": unchanged,
        "skipped": skipped,
        "failed": failed,
        "details": details,
    }


def replace_in_saved_config_posts(config: dict, old_str: str, new_str: str) -> int:
    """Replaces old_str -> new_str inside saved pre_post, post_post, and auto_posts."""
    if not old_str:
        return 0

    updated_count = 0

    def _replace_post_obj(post_obj: Optional[dict]) -> bool:
        if not isinstance(post_obj, dict):
            return False
        changed = False
        for field in ("text", "caption"):
            val = post_obj.get(field)
            if isinstance(val, str) and old_str in val:
                post_obj[field] = val.replace(old_str, new_str)
                changed = True
        return changed

    for key in ("pre_post", "post_post"):
        if _replace_post_obj(config.get(key)):
            updated_count += 1

    for ap in config.get("auto_posts", []):
        if _replace_post_obj(ap):
            updated_count += 1

    for ch in config.get("channels", []):
        for key in ("pre_post", "post_post"):
            if _replace_post_obj(ch.get(key)):
                updated_count += 1

    return updated_count

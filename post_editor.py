import os
import re
import json
import html
import time
import asyncio
import logging
import httpx
from typing import List, Dict, Optional, Tuple, Callable, Awaitable
from telegram import MessageEntity, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut

logger = logging.getLogger("PostEditor")

TRACKED_POSTS_FILE = os.path.join(os.path.dirname(__file__), "tracked_posts.json")
MAX_TRACKED_PER_CHANNEL = 5000
MAX_RANGE_SPAN = 2000

PRIVATE_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me)/c/(\d+)/(\d+)(?:-(\d+))?(?:[^\s]*)?", re.IGNORECASE)
PUBLIC_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})/(\d+)(?:-(\d+))?(?:[^\s]*)?", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def _load_tracked_raw() -> Dict[str, dict]:
    if not os.path.exists(TRACKED_POSTS_FILE):
        return {}
    try:
        with open(TRACKED_POSTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                return {}
            normalized = {}
            for k, v in data.items():
                if isinstance(v, list):
                    normalized[k] = {"ids": [int(x) for x in v], "urls": {}}
                elif isinstance(v, dict):
                    ids = [int(x) for x in v.get("ids", [])]
                    urls = v.get("urls", {}) if isinstance(v.get("urls"), dict) else {}
                    normalized[k] = {"ids": ids, "urls": urls}
            return normalized
    except Exception:
        return {}


def load_tracked_posts() -> Dict[str, List[int]]:
    raw = _load_tracked_raw()
    return {k: v["ids"] for k, v in raw.items()}


def load_tracked_entries(chat_key: str) -> Tuple[List[int], Dict[str, List[str]]]:
    raw = _load_tracked_raw()
    entry = raw.get(chat_key, {})
    return entry.get("ids", []), entry.get("urls", {})


def record_tracked_post(chat_id, message_id: int, urls: Optional[List[str]] = None):
    if chat_id is None or not message_id:
        return
    key = str(chat_id).strip()
    data = _load_tracked_raw()
    entry = data.get(key) or {"ids": [], "urls": {}}
    ids = entry.get("ids", [])
    url_map = entry.get("urls", {})

    mid = int(message_id)
    if mid not in ids:
        ids.append(mid)
    if len(ids) > MAX_TRACKED_PER_CHANNEL:
        removed = set(ids[:-MAX_TRACKED_PER_CHANNEL])
        ids = ids[-MAX_TRACKED_PER_CHANNEL:]
        for r_id in removed:
            url_map.pop(str(r_id), None)

    if urls is not None:
        url_map[str(mid)] = list(dict.fromkeys(urls))

    data[key] = {"ids": ids, "urls": url_map}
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
    Supports single posts (https://t.me/username/123, https://t.me/c/123456/78)
    and ranges (https://t.me/c/123456/10-200).
    """
    if not raw_text:
        return []

    matches: List[Tuple[int, Dict]] = []

    def _expand_range(start_id: int, end_id: Optional[str]) -> List[int]:
        if not end_id:
            return [start_id]
        hi = int(end_id)
        lo = min(start_id, hi)
        hi = max(start_id, hi)
        if hi - lo + 1 > MAX_RANGE_SPAN:
            lo = hi - MAX_RANGE_SPAN + 1
        return list(range(hi, lo - 1, -1))

    for m in PRIVATE_LINK_RE.finditer(raw_text):
        chat_num = m.group(1)
        start_id = int(m.group(2))
        end_id = m.group(3)
        for msg_id in _expand_range(start_id, end_id):
            matches.append((m.start(), {
                "chat_id": f"-100{chat_num}",
                "message_id": msg_id,
                "url": m.group(0).rstrip(".,);") if not end_id else f"https://t.me/c/{chat_num}/{msg_id}",
                "label": f"-100{chat_num}/{msg_id}"
            }))

    for m in PUBLIC_LINK_RE.finditer(raw_text):
        username = m.group(1)
        if username.lower() in ("c", "s"):
            continue
        start_id = int(m.group(2))
        end_id = m.group(3)
        for msg_id in _expand_range(start_id, end_id):
            matches.append((m.start(), {
                "chat_id": f"@{username}",
                "message_id": msg_id,
                "url": m.group(0).rstrip(".,);") if not end_id else f"https://t.me/{username}/{msg_id}",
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


def extract_urls_from_snapshot(
    text: str,
    entities: Optional[List] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None
) -> List[str]:
    """Extracts unique URLs from visible text, hidden text_link entities, and inline URL buttons."""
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

    if reply_markup and getattr(reply_markup, "inline_keyboard", None):
        for row in reply_markup.inline_keyboard:
            for btn in row:
                u = getattr(btn, "url", None)
                if u and u not in seen:
                    seen.add(u)
                    urls.append(u)

    return urls


def replace_reply_markup_urls(
    reply_markup: Optional[InlineKeyboardMarkup],
    old_str: str,
    new_str: str
) -> Tuple[Optional[InlineKeyboardMarkup], bool]:
    """Replaces old_str -> new_str inside any InlineKeyboardButton URLs, preserving other buttons."""
    if not reply_markup or not getattr(reply_markup, "inline_keyboard", None) or not old_str:
        return reply_markup, False

    changed = False
    new_rows = []
    for row in reply_markup.inline_keyboard:
        new_row = []
        for btn in row:
            btn_url = getattr(btn, "url", None)
            if btn_url and old_str in btn_url:
                updated_url = btn_url.replace(old_str, new_str)
                changed = True
                new_row.append(InlineKeyboardButton(text=btn.text, url=updated_url))
            else:
                new_row.append(btn)
        new_rows.append(new_row)

    if not changed:
        return reply_markup, False
    return InlineKeyboardMarkup(new_rows), True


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
    Reads an existing channel message's content, media flag, entities, inline buttons, and URLs
    by temporarily forwarding it to the admin chat and immediately deleting the copy.
    Automatically backs off and retries on Telegram flood control (RetryAfter).
    """
    fwd = None
    last_err = "Unknown error"
    for attempt in range(4):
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
            reply_markup = getattr(fwd, "reply_markup", None)
            urls = extract_urls_from_snapshot(text, entities, reply_markup=reply_markup)
            return {
                "ok": True,
                "is_media": is_media,
                "text": text,
                "entities": entities,
                "reply_markup": reply_markup,
                "urls": urls,
            }
        except RetryAfter as e:
            last_err = f"Rate limited ({e.retry_after}s)"
            wait_s = min(float(e.retry_after) + 1.0, 65.0)
            logger.warning(f"forward_message RetryAfter {wait_s}s on {chat_id}/{message_id}")
            await asyncio.sleep(wait_s)
        except (TimedOut, NetworkError) as e:
            last_err = str(e)
            if attempt < 3:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            return {"ok": False, "error": last_err}
        except TelegramError as e:
            return {"ok": False, "error": str(e)}
        finally:
            if fwd is not None:
                try:
                    await bot.delete_message(chat_id=admin_chat_id, message_id=fwd.message_id)
                except Exception:
                    pass
                fwd = None
    return {"ok": False, "error": last_err}


async def apply_post_edit(
    bot,
    chat_id: str,
    message_id: int,
    new_text: str,
    is_media: Optional[bool] = None,
    entities: Optional[List[MessageEntity]] = None,
    parse_mode: Optional[str] = None,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    markup_only: bool = False
) -> Tuple[bool, str]:
    """
    Edits a live Telegram channel post (text messages, media captions, and inline URL keyboards).
    Automatically retries on RetryAfter flood limits.
    Returns: (success, status_note)
    """
    async def _edit_text():
        kwargs = {"chat_id": chat_id, "message_id": message_id, "text": new_text}
        if entities:
            kwargs["entities"] = entities
        elif parse_mode:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        try:
            await bot.edit_message_text(**kwargs)
        except BadRequest as e:
            msg_lower = str(e).lower()
            if "not modified" in msg_lower:
                return "unchanged"
            if (entities or parse_mode) and ("parse" in msg_lower or "entit" in msg_lower):
                fallback_kw = {"chat_id": chat_id, "message_id": message_id, "text": new_text}
                if reply_markup is not None:
                    fallback_kw["reply_markup"] = reply_markup
                await bot.edit_message_text(**fallback_kw)
                return "updated"
            raise
        return "updated"

    async def _edit_caption():
        kwargs = {"chat_id": chat_id, "message_id": message_id, "caption": new_text}
        if entities:
            kwargs["caption_entities"] = entities
        elif parse_mode:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        try:
            await bot.edit_message_caption(**kwargs)
        except BadRequest as e:
            msg_lower = str(e).lower()
            if "not modified" in msg_lower:
                return "unchanged"
            if (entities or parse_mode) and ("parse" in msg_lower or "entit" in msg_lower):
                fallback_kw = {"chat_id": chat_id, "message_id": message_id, "caption": new_text}
                if reply_markup is not None:
                    fallback_kw["reply_markup"] = reply_markup
                await bot.edit_message_caption(**fallback_kw)
                return "updated"
            raise
        return "updated"

    async def _edit_markup():
        await bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup
        )
        return "updated"

    last_err = "Edit failed"
    for attempt in range(4):
        try:
            if markup_only and reply_markup is not None:
                status = await _edit_markup()
                return True, status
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
            last_err = f"Rate limited: retry after {e.retry_after}s"
            wait_s = min(float(e.retry_after) + 1.0, 65.0)
            logger.warning(f"edit_message RetryAfter {wait_s}s on {chat_id}/{message_id}")
            await asyncio.sleep(wait_s)
        except (TimedOut, NetworkError) as e:
            last_err = str(e)
            if attempt < 3:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            return False, last_err
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return True, "unchanged"
            return False, str(e)
        except TelegramError as e:
            return False, str(e)
    return False, last_err


async def scan_public_channel_full(
    username: str,
    old_link: str,
    max_pages: Optional[int] = None,
    concurrency: int = 6,
    progress_cb: Optional[Callable[[Dict], Awaitable[None]]] = None,
    cancel_check: Optional[Callable[[], bool]] = None
) -> Tuple[List[int], Dict]:
    """
    Scans a public Telegram channel's web archive (t.me/s/<username>) from latest down to post #1
    using parallel ID-window workers (or bounded by `max_pages` if supplied).
    Returns: (sorted_matched_ids, stats_dict)
    """
    if not username or not old_link:
        return [], {"pages_fetched": 0, "posts_scanned": 0, "newest_id": None, "oldest_id": None}

    uname = username.lstrip("@")
    post_re = re.compile(rf'data-post="{re.escape(uname)}/(\d+)"', re.IGNORECASE)
    author_re = re.compile(r'<div class="tgme_widget_message_author[^"]*".*?</div>', re.S)
    limits = httpx.Limits(max_connections=concurrency + 4, max_keepalive_connections=concurrency + 4)

    pages_fetched = 0
    last_report_ts = time.monotonic()

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, limits=limits) as client:
        async def fetch_page(before: Optional[int] = None) -> Tuple[List[int], List[int]]:
            url = f"https://t.me/s/{uname}" + (f"?before={before}" if before else "")
            for attempt in range(4):
                if cancel_check and cancel_check():
                    return [], []
                try:
                    resp = await client.get(url)
                    if resp.status_code == 429:
                        await asyncio.sleep(2.0 * (attempt + 1))
                        continue
                    if resp.status_code != 200:
                        return [], []
                    chunks = re.split(r'(?=<div class="tgme_widget_message_wrap\b)', resp.text)
                    page_ids: List[int] = []
                    matched: List[int] = []
                    for chunk in chunks:
                        m = post_re.search(chunk)
                        if not m:
                            continue
                        mid = int(m.group(1))
                        page_ids.append(mid)
                        body = author_re.sub("", chunk, count=1)
                        if old_link in html.unescape(body):
                            matched.append(mid)
                    return page_ids, matched
                except Exception as e:
                    if attempt == 3:
                        logger.warning(f"Public scan error for @{uname} (before={before}): {e}")
                    await asyncio.sleep(1.0 * (attempt + 1))
            return [], []

        p1_ids, p1_matched = await fetch_page(None)
        pages_fetched += 1
        if not p1_ids:
            return [], {"pages_fetched": pages_fetched, "posts_scanned": 0, "newest_id": None, "oldest_id": None}

        all_seen = set(p1_ids)
        all_matched = set(p1_matched)
        newest_p1 = max(p1_ids)
        oldest_p1 = min(p1_ids)

        if oldest_p1 <= 1 or (max_pages is not None and max_pages <= 1):
            return sorted(all_matched), {
                "pages_fetched": pages_fetched,
                "posts_scanned": len(all_seen),
                "newest_id": newest_p1,
                "oldest_id": oldest_p1,
            }

        # If caller asked for a small fixed page limit, paginate sequentially
        if max_pages is not None and max_pages <= 10:
            before = oldest_p1
            for _ in range(max_pages - 1):
                if cancel_check and cancel_check():
                    break
                pids, pm = await fetch_page(before)
                pages_fetched += 1
                if not pids:
                    break
                all_seen.update(pids)
                all_matched.update(pm)
                oldest = min(pids)
                if before == oldest or oldest <= 1:
                    break
                before = oldest
            return sorted(all_matched), {
                "pages_fetched": pages_fetched,
                "posts_scanned": len(all_seen),
                "newest_id": newest_p1,
                "oldest_id": min(all_seen),
            }

        # Full-channel parallel window scan down to post #1 (or max_pages ceiling)
        eff_concurrency = min(concurrency, max(1, oldest_p1 // 60))
        window_size = max(120, min(600, (oldest_p1 // eff_concurrency) + 1))
        ranges: List[Tuple[int, int]] = []
        hi = oldest_p1
        while hi > 1:
            lo = max(1, hi - window_size)
            ranges.append((lo, hi))
            hi = lo

        total_page_budget = max_pages if max_pages is not None else 10000
        sem = asyncio.Semaphore(eff_concurrency)

        async def scan_window(lo: int, hi: int) -> Tuple[set, set]:
            nonlocal pages_fetched, last_report_ts
            w_seen = set()
            w_matched = set()
            before = hi + 1
            while pages_fetched < total_page_budget:
                if cancel_check and cancel_check():
                    break
                async with sem:
                    pids, pm = await fetch_page(before)
                pages_fetched += 1
                if not pids:
                    break
                w_seen.update(pids)
                w_matched.update(pm)
                oldest = min(pids)
                if progress_cb and (time.monotonic() - last_report_ts) >= 4.0:
                    last_report_ts = time.monotonic()
                    try:
                        await progress_cb({
                            "username": uname,
                            "pages_fetched": pages_fetched,
                            "posts_scanned": len(all_seen) + len(w_seen),
                            "matches_found": len(all_matched) + len(w_matched),
                        })
                    except Exception:
                        pass
                if oldest <= lo or oldest <= 1 or before == oldest:
                    break
                before = oldest
            return w_seen, w_matched

        results = await asyncio.gather(*(scan_window(lo, hi) for lo, hi in ranges))
        for w_seen, w_matched in results:
            all_seen.update(w_seen)
            all_matched.update(w_matched)

    return sorted(all_matched), {
        "pages_fetched": pages_fetched,
        "posts_scanned": len(all_seen),
        "newest_id": newest_p1,
        "oldest_id": min(all_seen) if all_seen else oldest_p1,
    }


async def scan_public_channel_html(username: str, old_link: str, max_pages: Optional[int] = None) -> List[int]:
    """Scans a public Telegram channel via t.me/s/<username> and returns matching message IDs."""
    matched_ids, _ = await scan_public_channel_full(username, old_link, max_pages=max_pages)
    return matched_ids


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
    max_pages: Optional[int] = None,
    progress_cb: Optional[Callable[[str], Awaitable[None]]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    target_channel_ids: Optional[List[str]] = None
) -> Dict:
    """
    Finds every post across configured channels (or scoped `target_channel_ids`) containing `old_link`
    and replaces it with `new_link`.
    """
    all_channels = config.get("channels", [])
    if target_channel_ids:
        scope = {str(cid).strip().lower() for cid in target_channel_ids if str(cid).strip()}
        channels = [c for c in all_channels if str(c.get("channel_id", "")).strip().lower() in scope]
    else:
        channels = all_channels

    candidates: List[Dict] = []
    seen = set()
    channels_scanned = 0
    total_posts_scanned = 0
    private_channels: List[str] = []

    for ch in channels:
        if cancel_check and cancel_check():
            break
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
        public_matched_ids = set()
        newest_html_id = 0

        if username:
            if progress_cb:
                try:
                    await progress_cb(f"🔎 <b>@{html.escape(username)}</b> ke saare posts (#1 se latest tak) scan ho rahe hain...")
                except Exception:
                    pass

            async def _on_scan_progress(st: Dict):
                if progress_cb:
                    await progress_cb(
                        f"🔎 <b>@{html.escape(st['username'])}</b> scan chal raha hai...\n"
                        f"• Pages: <b>{st['pages_fetched']}</b> | Posts checked: <b>~{st['posts_scanned']}</b> | Matches: <b>{st['matches_found']}</b>"
                    )

            matched_list, scan_stats = await scan_public_channel_full(
                username,
                old_link,
                max_pages=max_pages,
                progress_cb=_on_scan_progress,
                cancel_check=cancel_check
            )
            total_posts_scanned += int(scan_stats.get("posts_scanned", 0))
            newest_html_id = int(scan_stats.get("newest_id") or 0)
            for mid in matched_list:
                candidate_ids.add(mid)
                public_matched_ids.add(mid)
        else:
            private_channels.append(cid)

        if pinned_id:
            candidate_ids.add(int(pinned_id))

        # Include tracked posts: for public channels, only brand-new posts beyond web cache or known URL matches;
        # for private channels, include matching URL entries or legacy entries without saved URL metadata.
        for k in (cid, f"@{username}" if username else ""):
            if not k:
                continue
            t_ids, t_urls = load_tracked_entries(k)
            for mid in t_ids:
                url_list = t_urls.get(str(mid))
                if url_list is not None:
                    if any(old_link in u for u in url_list):
                        candidate_ids.add(int(mid))
                elif not username or (newest_html_id and int(mid) >= newest_html_id - 10):
                    candidate_ids.add(int(mid))
            total_posts_scanned += len(t_ids) if not username else 0

        for mid in sorted(candidate_ids, reverse=True):
            dedup_key = (cid.lower(), mid)
            if dedup_key not in seen:
                seen.add(dedup_key)
                candidates.append({
                    "chat_id": cid,
                    "username": username,
                    "message_id": mid,
                    "url": _format_post_link(cid, username, mid),
                    "label": f"@{username}/{mid}" if username else f"{cid}/{mid}",
                    "from_public_scan": mid in public_matched_ids,
                })

    updated, unchanged, skipped, failed = 0, 0, 0, 0
    details: List[str] = []
    last_edit_report = time.monotonic()
    total_candidates = len(candidates)

    for idx, item in enumerate(candidates, start=1):
        if cancel_check and cancel_check():
            details.append("🛑 Admin dwara cancel kar diya gaya.")
            break

        if progress_cb and (time.monotonic() - last_edit_report) >= 4.0:
            last_edit_report = time.monotonic()
            try:
                await progress_cb(
                    f"✏️ <b>Posts update ho rahe hain ({idx}/{total_candidates})...</b>\n"
                    f"✅ Updated: <b>{updated}</b> | ⏭️ Same: <b>{unchanged}</b> | ❌ Failed: <b>{failed}</b>"
                )
            except Exception:
                pass

        snap = await fetch_post_snapshot(bot, admin_chat_id, item["chat_id"], item["message_id"])
        if not snap.get("ok"):
            if item.get("from_public_scan"):
                failed += 1
                details.append(f"❌ {item['url']}: Read failed ({snap.get('error', 'error')})")
            continue

        new_text, new_entities, text_changed = replace_with_entities(
            snap["text"], snap["entities"], old_link, new_link
        )
        new_markup, markup_changed = replace_reply_markup_urls(
            snap.get("reply_markup"), old_link, new_link
        )

        if not text_changed and not markup_changed:
            skipped += 1
            continue

        ok, note = await apply_post_edit(
            bot,
            item["chat_id"],
            item["message_id"],
            new_text,
            is_media=snap["is_media"],
            entities=new_entities,
            reply_markup=new_markup if snap.get("reply_markup") is not None else None,
            markup_only=(markup_changed and not text_changed)
        )
        if ok:
            new_urls = extract_urls_from_snapshot(new_text, new_entities, reply_markup=new_markup)
            record_tracked_post(item["chat_id"], item["message_id"], urls=new_urls)
            if note == "unchanged":
                unchanged += 1
                details.append(f"⏭️ {item['url']} (already same)")
            else:
                updated += 1
                details.append(f"✅ {item['url']}")
        else:
            failed += 1
            details.append(f"❌ {item['url']}: {note}")

        await asyncio.sleep(0.55 if total_candidates > 15 else 0.35)

    return {
        "channels_scanned": channels_scanned,
        "posts_scanned": total_posts_scanned,
        "candidates_checked": total_candidates,
        "updated": updated,
        "unchanged": unchanged,
        "skipped": skipped,
        "failed": failed,
        "private_channels": private_channels,
        "cancelled": bool(cancel_check and cancel_check()),
        "details": details,
    }


def _saved_post_has_str(post_obj: Optional[dict], needle: str) -> bool:
    return isinstance(post_obj, dict) and (
        needle in (post_obj.get("text") or "") or needle in (post_obj.get("caption") or "")
    )


def count_saved_config_matches(config: dict, old_str: str, target_channel_ids: Optional[List[str]] = None) -> int:
    """Counts saved config posts matching `old_str`, optionally scoped to specific channels."""
    if not old_str:
        return 0
    scope = {str(c).strip().lower() for c in (target_channel_ids or []) if str(c).strip()}
    cnt = 0
    if not scope:
        for key in ("pre_post", "post_post"):
            if _saved_post_has_str(config.get(key), old_str):
                cnt += 1
        for ap in config.get("auto_posts", []):
            if _saved_post_has_str(ap, old_str):
                cnt += 1
        for ch in config.get("channels", []):
            for key in ("pre_post", "post_post"):
                if _saved_post_has_str(ch.get(key), old_str):
                    cnt += 1
        return cnt

    for ch in config.get("channels", []):
        cid = str(ch.get("channel_id", "")).strip().lower()
        if cid not in scope:
            continue
        if _saved_post_has_str(ch.get("pre_post") or config.get("pre_post"), old_str):
            cnt += 1
        if _saved_post_has_str(ch.get("post_post") or config.get("post_post"), old_str):
            cnt += 1
    for ap in config.get("auto_posts", []):
        ap_ch = [str(c).strip().lower() for c in (ap.get("channels") or []) if str(c).strip()]
        if ap_ch and all(c in scope for c in ap_ch) and _saved_post_has_str(ap, old_str):
            cnt += 1
    return cnt


def replace_in_saved_config_posts(
    config: dict,
    old_str: str,
    new_str: str,
    target_channel_ids: Optional[List[str]] = None
) -> int:
    """Replaces old_str -> new_str inside saved pre_post, post_post, and auto_posts (supports per-channel scope)."""
    if not old_str:
        return 0

    import copy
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

    scope = {str(c).strip().lower() for c in (target_channel_ids or []) if str(c).strip()}
    if not scope:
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

    for ch in config.get("channels", []):
        cid = str(ch.get("channel_id", "")).strip().lower()
        if cid not in scope:
            continue
        for key in ("pre_post", "post_post"):
            if ch.get(key):
                if _replace_post_obj(ch[key]):
                    updated_count += 1
            elif config.get(key):
                cloned = copy.deepcopy(config[key])
                if _replace_post_obj(cloned):
                    ch[key] = cloned
                    updated_count += 1

    for ap in config.get("auto_posts", []):
        ap_ch = [str(c).strip().lower() for c in (ap.get("channels") or []) if str(c).strip()]
        if ap_ch and all(c in scope for c in ap_ch):
            if _replace_post_obj(ap):
                updated_count += 1

    return updated_count

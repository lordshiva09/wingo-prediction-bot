import asyncio
import random
import logging
from typing import Set
from telegram.error import BadRequest
from pattern_engine import format_prediction_message, generate_random_3digit_start
from config import save_config, load_config
from post_editor import record_tracked_post, extract_urls_from_snapshot

logger = logging.getLogger("SessionManager")

_active_sessions: Set[str] = set()

DEFAULT_WIN_STICKER = "CAACAgIAAxUAAWsCbGral9rywpD9GM1ir-76tYZEAAIbAAPANk8Tfb2Kg8tETWo9BA"
DEFAULT_LOSS_STICKER = "CAACAgIAAxUAAWsCbGo0r89aZy9vpey3_xIr1IqaAAIOAAPANk8TI1cURIdu1mU9BA"

def get_effective_channel_settings(channel_cfg: dict, config: dict) -> dict:
    """
    Resolves per-channel settings with fallback to global settings.
    Allows customizing each channel independently!
    """
    session_cfg = config.get("session_settings", {})
    has_custom_rounds = channel_cfg.get("rounds_per_session") is not None
    has_custom_wait = channel_cfg.get("interval_seconds") is not None
    has_custom_delay = channel_cfg.get("next_round_delay") is not None
    has_custom_wr = channel_cfg.get("win_rate") is not None
    has_custom_rand = channel_cfg.get("random_round_mode") is not None
    has_custom_times = isinstance(channel_cfg.get("session_times"), list)
    has_custom_offset = channel_cfg.get("pre_post_minutes_before") is not None

    rounds_count = int(channel_cfg["rounds_per_session"] if has_custom_rounds else session_cfg.get("rounds_per_session", 6))
    round_wait = int(channel_cfg["interval_seconds"] if has_custom_wait else session_cfg.get("round_wait_seconds", 30))
    next_delay = int(channel_cfg["next_round_delay"] if has_custom_delay else session_cfg.get("next_round_delay", 5))

    # Win rate: per-channel override or global (default 0.80)
    win_rate = float(channel_cfg["win_rate"]) if has_custom_wr else float(session_cfg.get("win_rate", 0.80))

    # Random 3-digit round start mode (ON by default unless explicitly false)
    glob_rand = session_cfg.get("random_round_mode")
    global_random = bool(glob_rand) if glob_rand is not None else True
    random_round_mode = bool(channel_cfg["random_round_mode"]) if has_custom_rand else global_random

    # Session times & pre-post offset (per-channel or global)
    raw_times = channel_cfg["session_times"] if has_custom_times else session_cfg.get("session_times", ["11:00", "23:00"])
    session_times = list(dict.fromkeys(str(t).strip() for t in (raw_times or []) if str(t).strip()))
    pre_post_minutes_before = int(
        channel_cfg["pre_post_minutes_before"] if has_custom_offset else session_cfg.get("pre_post_minutes_before", 30)
    )

    # Stickers: per-channel override or global
    ch_stk = channel_cfg.get("stickers") or {}
    glob_stk = config.get("stickers") or {}
    stickers_cfg = {
        "win_sticker_id": ch_stk.get("win_sticker_id") or glob_stk.get("win_sticker_id") or DEFAULT_WIN_STICKER,
        "loss_sticker_id": ch_stk.get("loss_sticker_id") or glob_stk.get("loss_sticker_id") or DEFAULT_LOSS_STICKER
    }

    # Pre & Post posts: per-channel override or global
    pre_post = channel_cfg.get("pre_post") or config.get("pre_post", {})
    post_post = channel_cfg.get("post_post") or config.get("post_post", {})

    return {
        "rounds_count": rounds_count,
        "round_wait": round_wait,
        "next_delay": next_delay,
        "win_rate": win_rate,
        "random_round_mode": random_round_mode,
        "stickers": stickers_cfg,
        "pre_post": pre_post,
        "post_post": post_post,
        "session_times": session_times,
        "pre_post_minutes_before": pre_post_minutes_before,
        "pattern_mode": channel_cfg.get("pattern_mode", "smart"),
        "has_custom_rounds": has_custom_rounds,
        "has_custom_wait": has_custom_wait,
        "has_custom_win_rate": has_custom_wr,
        "has_custom_random": has_custom_rand,
        "has_custom_times": has_custom_times,
        "has_custom_offset": has_custom_offset,
        "has_custom_pre_post": bool(channel_cfg.get("pre_post")),
        "has_custom_post_post": bool(channel_cfg.get("post_post")),
        "has_custom_win_sticker": bool(ch_stk.get("win_sticker_id")),
        "has_custom_loss_sticker": bool(ch_stk.get("loss_sticker_id")),
    }


def format_scorecard_message(channel_cfg: dict, wins: int, losses: int, total: int) -> str:
    """Formats the automatic Session Final Profit Scorecard."""
    accuracy = (wins / total * 100) if total > 0 else 0
    game_title = channel_cfg.get("game_title", "WINGO 30 SEC")

    scorecard = (
        f"📊━━━━━━━━━━━━━━━━━━━━📊\n"
        f"   🏆 𝗦𝗘𝗦𝗦𝗜𝗢𝗡 𝗙𝗜𝗡𝗔𝗟 𝗥𝗘𝗣𝗢𝗥𝗧 🏆\n"
        f"📊━━━━━━━━━━━━━━━━━━━━📊\n\n"
        f"🎮 **Game**          : `{game_title}`\n"
        f"🎯 **Total Rounds**  : `{total}`\n"
        f"✅ **Passed (WIN)**  : `{wins} Rounds`\n"
        f"❌ **Failed (LOSS)** : `{losses} Rounds`\n"
        f"🔥 **Accuracy Rate** : `{accuracy:.1f}% Win Rate`\n"
        f"💰 **Status**        : `Massive Profit Booked 🤑`\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"💸 **MUST SEND YOUR WINNING PROOFS** 💸\n"
        f"🔔 Turn Notifications ON for Next Session!"
    )
    return scorecard


async def send_custom_post(bot, chat_id: str, post_data: dict):
    """Sends a configured text, photo, video, animation, document, or sticker post to a chat/channel."""
    if not post_data:
        return None

    post_type = post_data.get("type", "text")
    caption = post_data.get("caption") or ""
    file_id = post_data.get("file_id")

    async def _send_with_markdown_fallback(sender, **kwargs):
        try:
            return await sender(parse_mode="Markdown", **kwargs)
        except BadRequest as err:
            err_l = str(err).lower()
            if "parse" in err_l or "entit" in err_l:
                return await sender(**kwargs)
            raise

    try:
        sent_msg = None
        if post_type == "photo" and file_id:
            sent_msg = await _send_with_markdown_fallback(bot.send_photo, chat_id=chat_id, photo=file_id, caption=caption)
        elif post_type == "video" and file_id:
            sent_msg = await _send_with_markdown_fallback(bot.send_video, chat_id=chat_id, video=file_id, caption=caption)
        elif post_type == "animation" and file_id:
            sent_msg = await _send_with_markdown_fallback(bot.send_animation, chat_id=chat_id, animation=file_id, caption=caption)
        elif post_type == "document" and file_id:
            sent_msg = await _send_with_markdown_fallback(bot.send_document, chat_id=chat_id, document=file_id, caption=caption)
        elif post_type == "sticker" and file_id:
            sent_msg = await bot.send_sticker(chat_id=chat_id, sticker=file_id)
        else:
            text = post_data.get("text", "")
            if text:
                sent_msg = await _send_with_markdown_fallback(bot.send_message, chat_id=chat_id, text=text)

        if sent_msg and str(chat_id).startswith(("-100", "@")):
            msg_txt = getattr(sent_msg, "caption", None) or getattr(sent_msg, "text", None) or ""
            msg_ents = getattr(sent_msg, "caption_entities", None) or getattr(sent_msg, "entities", None) or []
            urls = extract_urls_from_snapshot(msg_txt, msg_ents, reply_markup=getattr(sent_msg, "reply_markup", None))
            record_tracked_post(chat_id, sent_msg.message_id, urls=urls)
        return sent_msg
    except Exception as e:
        logger.error(f"Error sending custom post to {chat_id}: {e}")
    return None


async def send_result_sticker(bot, chat_id: str, is_win: bool, round_num: int, stickers_cfg: dict):
    """Sends either the WIN or LOSS sticker directly to the channel."""
    sticker_id = None
    if isinstance(stickers_cfg, dict):
        sticker_id = stickers_cfg.get("win_sticker_id") if is_win else stickers_cfg.get("loss_sticker_id")

    if not sticker_id:
        sticker_id = DEFAULT_WIN_STICKER if is_win else DEFAULT_LOSS_STICKER

    sent = False
    try:
        await bot.send_sticker(chat_id=chat_id, sticker=sticker_id)
        sent = True
        logger.info(f"Sticker {sticker_id} successfully sent to {chat_id}")
    except Exception as e:
        logger.error(f"Failed to send sticker {sticker_id}: {e}. Retrying with default sticker...")
        fallback_stk = DEFAULT_WIN_STICKER if is_win else DEFAULT_LOSS_STICKER
        try:
            await bot.send_sticker(chat_id=chat_id, sticker=fallback_stk)
            sent = True
        except Exception as e2:
            logger.error(f"Even default sticker failed: {e2}")

    if not sent:
        if is_win:
            text = f"✅✅ **WINNER WINNER** 🎯\n🎯 Round {round_num} PASSED! 💚🤑"
        else:
            text = f"❌ **LOSS** (Round {round_num})\n👉 Recover in next round with 3X Fund! ❤️"
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown")


async def run_channel_session(bot, channel_cfg: dict, config: dict):
    """
    Executes a complete prediction session for a single channel:
    - Custom rounds per channel (default 6)
    - Custom win rate per channel (default 80%)
    - Win / Loss Sticker
    - Automatic Session Profit Scorecard
    - Post-session announcement at the end
    """
    channel_id = str(channel_cfg.get("channel_id"))
    if channel_id in _active_sessions:
        logger.warning(f"Session already running for {channel_id}, skipping duplicate trigger.")
        return

    _active_sessions.add(channel_id)

    # Resolve channel-specific effective settings
    eff = get_effective_channel_settings(channel_cfg, config)
    rounds_count = eff["rounds_count"]
    round_wait = eff["round_wait"]
    next_delay = eff["next_delay"]
    win_rate = eff["win_rate"]
    stickers_cfg = eff["stickers"]
    post_post = eff["post_post"]

    logger.info(f"Starting {rounds_count}-round session for {channel_id} (Win rate: {win_rate*100:.1f}%)")

    wins_count = 0
    losses_count = 0

    try:
        if eff["random_round_mode"]:
            start_round = generate_random_3digit_start(rounds_count)
            live_cfg = load_config()
            live_ch = next(
                (c for c in live_cfg.get("channels", []) if str(c.get("channel_id")) == channel_id),
                None
            )
            if live_ch is not None:
                live_ch["current_round"] = start_round
                save_config(live_cfg)
            channel_cfg["current_round"] = start_round
            logger.info(f"[{channel_id}] Random 3-digit start assigned: {start_round} -> {start_round + rounds_count - 1}")

        for r_idx in range(1, rounds_count + 1):
            # Reload fresh settings before each round so live edits aren't lost
            live_cfg = load_config()
            live_ch = next(
                (c for c in live_cfg.get("channels", []) if str(c.get("channel_id")) == channel_id),
                channel_cfg
            )
            eff_live = get_effective_channel_settings(live_ch, live_cfg)
            stickers_cfg = eff_live["stickers"]
            win_rate = eff_live["win_rate"]
            round_wait = eff_live["round_wait"]
            next_delay = eff_live["next_delay"]

            # 1. Format and send prediction message
            pred_text, round_sent = format_prediction_message(live_ch)
            await bot.send_message(chat_id=live_ch["channel_id"], text=pred_text, parse_mode="Markdown")
            # Reload fresh config after await so concurrent channels or admin edits aren't overwritten
            fresh_cfg = load_config()
            fresh_ch = next(
                (c for c in fresh_cfg.get("channels", []) if str(c.get("channel_id")) == channel_id),
                None
            )
            if fresh_ch is not None:
                fresh_ch["current_round"] = live_ch["current_round"]
                save_config(fresh_cfg)
            channel_cfg["current_round"] = live_ch["current_round"]
            logger.info(f"[{channel_id}] Round {r_idx}/{rounds_count} (Period #{round_sent}) prediction sent.")

            # 2. Wait for round duration (e.g. 30 seconds for Wingo 30s)
            await asyncio.sleep(round_wait)

            # 3. Determine Win / Loss
            is_win = random.random() < win_rate
            if is_win:
                wins_count += 1
            else:
                losses_count += 1

            # 4. Send Result Sticker
            await send_result_sticker(bot, channel_cfg["channel_id"], is_win, round_sent, stickers_cfg)
            outcome = "WIN ✅" if is_win else "LOSS ❌"
            logger.info(f"[{channel_id}] Round {round_sent} Result: {outcome} sticker sent.")

            # 5. Delay before next round prediction (if not last round)
            if r_idx < rounds_count:
                await asyncio.sleep(next_delay)

        # 6. Session Finished -> Send Automatic Session Profit Scorecard!
        await asyncio.sleep(2)
        live_cfg = load_config()
        live_ch = next(
            (c for c in live_cfg.get("channels", []) if str(c.get("channel_id")) == channel_id),
            channel_cfg
        )
        scorecard_text = format_scorecard_message(live_ch, wins_count, losses_count, rounds_count)
        await bot.send_message(chat_id=live_ch["channel_id"], text=scorecard_text, parse_mode="Markdown")
        logger.info(f"[{channel_id}] Scorecard posted: {wins_count} Wins, {losses_count} Losses ({wins_count/rounds_count*100:.1f}%)")

        # 7. Send End Announcement Post (Sticker or Custom Message)
        await asyncio.sleep(2)
        live_cfg = load_config()
        live_ch = next(
            (c for c in live_cfg.get("channels", []) if str(c.get("channel_id")) == channel_id),
            channel_cfg
        )
        eff_live = get_effective_channel_settings(live_ch, live_cfg)
        await send_custom_post(bot, live_ch["channel_id"], eff_live["post_post"])
        logger.info(f"[{channel_id}] Full {rounds_count}-round session completed successfully!")

    except Exception as e:
        logger.error(f"Error during session execution for {channel_id}: {e}")
        admin_ids = config.get("admin_ids", [])
        for admin_id in admin_ids:
            try:
                await bot.send_message(
                    chat_id=admin_id,
                    text=f"⚠️ **Channel Message Error:**\nChannel `{channel_id}` me prediction bhejne me error aaya:\n`{e}`\n\nKripya check karein ki bot channel me Admin hai aur 'Post Messages' permission on hai.",
                    parse_mode="Markdown"
                )
            except Exception:
                pass
    finally:
        _active_sessions.discard(channel_id)


async def broadcast_pre_session(bot, config: dict):
    """Sends the 30-minute pre-announcement post to each channel using its effective pre_post."""
    channels = config.get("channels", [])
    logger.info("Broadcasting pre-session post to all active channels...")

    for ch in channels:
        if ch.get("is_active", True):
            eff = get_effective_channel_settings(ch, config)
            await send_custom_post(bot, ch["channel_id"], eff["pre_post"])


async def broadcast_session(bot, config: dict):
    """Triggers the session in all active channels simultaneously."""
    channels = config.get("channels", [])
    logger.info("Triggering scheduled session for all active channels...")

    tasks = []
    for ch in channels:
        if ch.get("is_active", True):
            task = asyncio.create_task(run_channel_session(bot, ch, config))
            tasks.append(task)

    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def broadcast_autopost(bot, config: dict, autopost_item: dict) -> list:
    """Broadcasts a scheduled or manual auto-post item to its target active channels."""
    if not autopost_item:
        return []

    channels = config.get("channels", [])
    target_ids = {str(cid).strip().lower() for cid in (autopost_item.get("channels") or [])}
    sent_results = []

    for ch in channels:
        if not ch.get("is_active", True):
            continue
        cid = str(ch.get("channel_id"))
        if target_ids and cid.strip().lower() not in target_ids:
            continue

        msg = await send_custom_post(bot, ch["channel_id"], autopost_item)
        if msg:
            if getattr(msg, "chat", None) and getattr(msg.chat, "username", None):
                link = f"https://t.me/{msg.chat.username}/{msg.message_id}"
            elif cid.startswith("-100"):
                link = f"https://t.me/c/{cid[4:]}/{msg.message_id}"
            else:
                link = f"{cid}/{msg.message_id}"
            sent_results.append({"channel_id": cid, "message_id": msg.message_id, "link": link})

    return sent_results

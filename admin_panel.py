import html
import asyncio
import logging
import datetime
import zoneinfo
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, MessageOriginChannel
from telegram.ext import ContextTypes
from config import load_config, save_config
from session_manager import (
    run_channel_session,
    send_custom_post,
    send_result_sticker,
    broadcast_autopost,
    get_effective_channel_settings
)
from post_editor import (
    parse_telegram_post_links,
    extract_urls_from_snapshot,
    replace_reply_markup_urls,
    replace_with_entities,
    fetch_post_snapshot,
    apply_post_edit,
    replace_in_saved_config_posts,
    record_tracked_post,
    discover_and_replace_link_across_channels
)

logger = logging.getLogger("AdminPanel")
IST = zoneinfo.ZoneInfo("Asia/Kolkata")

# Admin waiting state tracking
_admin_waiting_state = {}
_temp_sticker_cache = {}
_temp_post_cache = {}
_autopost_draft = {}
_editpost_sessions = {}
_active_replace_tasks = {}

def is_admin(user_id: int, config: dict) -> bool:
    admin_ids = config.get("admin_ids", [])
    if not admin_ids:
        config["admin_ids"] = [user_id]
        save_config(config)
        return True
    return user_id in admin_ids

def find_channel(channels: list, channel_id: str):
    target = str(channel_id).strip().lower()
    for ch in channels:
        if str(ch.get("channel_id")).strip().lower() == target:
            return ch
    return None

def extract_message_data(message) -> dict:
    """Extracts text, photo, video, animation, document, or sticker data from a message object."""
    if message.photo:
        return {
            "type": "photo",
            "file_id": message.photo[-1].file_id,
            "caption": message.caption or "",
            "text": None
        }
    elif message.video:
        return {
            "type": "video",
            "file_id": message.video.file_id,
            "caption": message.caption or "",
            "text": None
        }
    elif message.animation:
        return {
            "type": "animation",
            "file_id": message.animation.file_id,
            "caption": message.caption or "",
            "text": None
        }
    elif message.document:
        return {
            "type": "document",
            "file_id": message.document.file_id,
            "caption": message.caption or "",
            "text": None
        }
    elif message.sticker:
        return {
            "type": "sticker",
            "file_id": message.sticker.file_id,
            "caption": None,
            "text": None
        }
    else:
        return {
            "type": "text",
            "file_id": None,
            "caption": None,
            "text": message.text or message.caption or ""
        }


def parse_times_tokens(tokens: list) -> tuple:
    """Parses HH:MM tokens into sorted unique ['11:00', ...] list or returns (None, error_msg)."""
    parsed = []
    for arg in tokens:
        t_clean = str(arg).replace(",", " ").strip()
        for t in t_clean.split():
            try:
                parts = t.split(":")
                if len(parts) != 2:
                    return None, f"⚠️ Invalid format: `{t}`. Format HH:MM hona chahiye."
                h, m = int(parts[0]), int(parts[1])
                if 0 <= h < 24 and 0 <= m < 60:
                    parsed.append(f"{h:02d}:{m:02d}")
                else:
                    return None, f"⚠️ Invalid time: `{t}`. Hours 0-23 aur Minutes 0-59 hone chahiye."
            except Exception:
                return None, f"⚠️ Invalid format: `{t}`. Format HH:MM hona chahiye."
    if not parsed:
        return None, "⚠️ Koi valid time nahi mila."
    return sorted(list(set(parsed))), None


def _reschedule_jobs(job_queue, config: dict):
    from bot import schedule_all_daily_jobs
    schedule_all_daily_jobs(job_queue, config)


def _post_preview_label(post_obj: dict, max_len: int = 42) -> str:
    ptype = post_obj.get("type", "text")
    raw = post_obj.get("text") or post_obj.get("caption") or f"[{ptype.upper()}]"
    clean = " ".join(str(raw).split())
    return (clean[:max_len] + "...") if len(clean) > max_len else clean


def _next_autopost_id(config: dict) -> int:
    existing = [int(a.get("id", 0)) for a in config.get("auto_posts", [])]
    return (max(existing) + 1) if existing else 1


def _split_replace_pair(raw_text: str):
    """Parses `old => new`, `old -> new`, or `old | new` into (old_str, new_str)."""
    for sep in ("=>", "->", "|"):
        if sep in raw_text:
            left, right = raw_text.split(sep, 1)
            old_s, new_s = left.strip(), right.strip()
            if old_s:
                return old_s, new_s
    return None, None


def _extract_post_refs_from_message(msg) -> list:
    """Extracts channel post refs from pasted t.me links OR forwarded channel posts."""
    links = parse_telegram_post_links(msg.text or msg.caption or "")
    origin = getattr(msg, "forward_origin", None)
    if isinstance(origin, MessageOriginChannel) and getattr(origin, "chat", None):
        cid = str(origin.chat.id)
        mid = int(origin.message_id)
        username = getattr(origin.chat, "username", None)
        url = f"https://t.me/{username}/{mid}" if username else f"https://t.me/c/{cid[4:] if cid.startswith('-100') else cid}/{mid}"
        label = f"@{username}/{mid}" if username else f"{cid}/{mid}"
        if not any(str(l["chat_id"]).lower() == cid.lower() and l["message_id"] == mid for l in links):
            links.append({"chat_id": cid, "message_id": mid, "url": url, "label": label})
    return links


def _get_global_random_round_mode(config: dict) -> bool:
    sess = (config or {}).get("session_settings", {})
    val = sess.get("random_round_mode")
    return bool(val) if val is not None else True


def _build_start_panel(config: dict):
    random_on = _get_global_random_round_mode(config)
    mode_label = (
        "🎲 ON (Random 3-Digit 100–994, 6 rounds +1)"
        if random_on
        else "🎯 OFF (Manual `/setround`)"
    )
    welcome_text = (
        "🤖 **WINGO 30 SEC Prediction Master Admin Panel**\n\n"
        "⚡ **Session Timing:** Subah 11:00 AM aur Raat 11:00 PM\n"
        "📢 **Pre-Post:** 30 minute pehle (10:30 AM & 10:30 PM)\n"
        "🎯 **Session:** 6 Rounds (80% Win Rate / 20% Loss Rate)\n"
        f"🔢 **Round Number Mode:** {mode_label}\n"
        "🏁 **Post-Post:** 6th Round ke baad automatically send hoga\n\n"
        "📌 **Quick Admin Actions:**\n"
        "• `/autopost` - Custom Auto-Posts schedule & manage karein\n"
        "• `/replacelink` ya `/editpost` - 1st link ko sabhi posts me 2nd link se replace karein\n"
        "• `/editposts` - Multiple channel posts ko ek saath edit karein\n"
        "• `/randomround` - Random 3-digit round (+1 × 6 rounds) ON/OFF karein\n"
        "• `/setprepost` - 30 min pehle wala post set karein\n"
        "• `/setpostpost` - Session end hone ke baad wala post set karein\n"
        "• `/status` - Bot live status aur upcoming schedule dekhein\n"
        "• `/settimes` - Session ke timing change karein (e.g. /settimes 11:00 16:00 23:00)\n"
        "• `/preview` - Saved posts aur stickers ka preview dekhein\n"
        "• `/startsession` - Abhi 6-round session start karein\n"
        "• `/help` - Sabhi commands ki list\n"
    )
    keyboard = [
        [
            InlineKeyboardButton("🚀 Start Session Now", callback_data="btn_start_session"),
            InlineKeyboardButton("📢 Send Pre-Post Now", callback_data="btn_send_prepost")
        ],
        [
            InlineKeyboardButton("📆 Auto Posts", callback_data="btn_autopost"),
            InlineKeyboardButton("🔗 Replace Link / Edit Posts", callback_data="btn_editposts")
        ],
        [
            InlineKeyboardButton("📊 Status & Schedule", callback_data="btn_status"),
            InlineKeyboardButton("👀 Preview Saved Posts", callback_data="btn_preview")
        ],
        [
            InlineKeyboardButton("📋 Channels List", callback_data="btn_list_channels"),
            InlineKeyboardButton("🎲 Random 3-Digit: ON" if random_on else "🎯 Random 3-Digit: OFF", callback_data="btn_toggle_random_round")
        ],
        [
            InlineKeyboardButton("⏸️ Pause All", callback_data="btn_pause_all"),
            InlineKeyboardButton("▶️ Resume All", callback_data="btn_resume_all")
        ]
    ]
    return welcome_text, InlineKeyboardMarkup(keyboard)


# --- COMMAND HANDLERS ---

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()

    if not is_admin(user_id, config):
        await update.message.reply_text("⛔ Aap is bot ke admin nahi hain.")
        return

    welcome_text, reply_markup = _build_start_panel(config)
    await update.message.reply_text(welcome_text, parse_mode="Markdown", reply_markup=reply_markup)


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await update.message.reply_text(f"👤 Aapka Telegram User ID: `{user_id}`", parse_mode="Markdown")


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    now_ist = datetime.datetime.now(IST)
    jobs = context.job_queue.jobs() if context.job_queue else []

    random_global = _get_global_random_round_mode(config)
    lines = [
        "🤖 **WINGO Prediction Bot Live Status**\n",
        f"🕒 **Bot Server Time (IST):** `{now_ist.strftime('%d-%b-%Y %I:%M:%S %p')}`",
        "🟢 **Status:** ONLINE & ACTIVE",
        f"🎲 **Round Mode:** {'`Random 3-Digit ON` (100–994, 6 rounds +1)' if random_global else '`Manual (/setround)`'}\n"
    ]

    channels = config.get("channels", [])
    active_ch = [c for c in channels if c.get("is_active", True)]
    lines.append(f"📢 **Active Channels ({len(active_ch)}):**")
    for c in active_ch:
        lines.append(f"• `{c.get('name')}` (`{c.get('channel_id')}`) | Round: `{c.get('current_round')}`")

    lines.append("\n⏰ **Daily Scheduled Sessions:**")
    session_times = config.get("session_settings", {}).get("session_times", ["11:00", "23:00"])
    for t in session_times:
        try:
            h, m = map(int, t.split(":"))
            lines.append(f"• 🎯 Session: `{datetime.time(h, m).strftime('%I:%M %p')}` (Pre-post: 30 min pehle)")
        except Exception:
            lines.append(f"• 🎯 Session: `{t}`")

    lines.append("\n⏳ **Next Scheduled Triggers:**")
    if jobs:
        valid_jobs = []
        for j in jobs:
            try:
                if j.next_t:
                    valid_jobs.append(j)
            except AttributeError:
                pass
        valid_jobs.sort(key=lambda x: x.next_t)
        for j in valid_jobs[:6]:
            next_run_str = j.next_t.astimezone(IST).strftime("%d-%b %I:%M %p")
            lines.append(f"• `{j.name}`: **{next_run_str}**")
        if not valid_jobs:
            lines.append("• Scheduler starting...")
    else:
        lines.append("• No jobs currently queued.")

    stickers = config.get("stickers", {})
    win_stk = "✅ Custom Set" if stickers.get("win_sticker_id") else "⚠️ Default"
    loss_stk = "✅ Custom Set" if stickers.get("loss_sticker_id") else "⚠️ Default"
    lines.append(f"\n🎨 **Stickers:** WIN: {win_stk} | LOSS: {loss_stk}")

    keyboard = [
        [
            InlineKeyboardButton("🚀 Start Session Now", callback_data="btn_start_session"),
            InlineKeyboardButton("🔄 Refresh Status", callback_data="btn_status")
        ]
    ]
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))


async def set_times_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "⚠️ Format: `/settimes <HH:MM> <HH:MM> ...`\n\n"
            "Example: `/settimes 11:00 16:00 23:00`\n"
            "*(24-hour format me dalein: 11:00 = 11 AM, 16:00 = 4 PM, 23:00 = 11 PM)*",
            parse_mode="Markdown"
        )
        return

    new_times, err = parse_times_tokens(args)
    if err:
        await update.message.reply_text(err, parse_mode="Markdown")
        return

    config.setdefault("session_settings", {})["session_times"] = new_times
    save_config(config)

    _reschedule_jobs(context.job_queue, config)

    formatted_times = ", ".join(new_times)
    await update.message.reply_text(
        f"✅ **Daily Session Timings update ho gayi hain!**\n\n"
        f"⏰ **New Times:** `{formatted_times}` (IST)\n"
        f"📢 Har session se **30 minutes pehle** automatically announcement post channel me jayega.\n\n"
        f"Check karne ke liye `/status` command dalein.",
        parse_mode="Markdown"
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    help_text = (
        "📖 **Admin Commands Guide**\n\n"
        "1️⃣ **Auto-Posts & Link Replacement:**\n"
        "• `/autopost` - Custom Auto-Posts add, schedule (IST), edit, ya send karein\n"
        "• `/replacelink` ya `/editpost` - 1st link jis-jis post me ho sabko 2nd link se badlein\n"
        "• `/editposts [t.me links...]` - Specific multiple posts ko ek saath edit karein\n\n"
        "2️⃣ **Custom Posts & Stickers:**\n"
        "• `/setprepost` - 30 minute pehle bhejne wala post set karein (Photo/Text/Forward)\n"
        "• `/setpostpost` - Session khatam hone ke baad wala post set karein\n"
        "• `/setwinsticker` - Win sticker set karein (reply karke ya send karke)\n"
        "• `/setlosssticker` - Loss sticker set karein (reply karke ya send karke)\n"
        "• `/preview` - Check karein ki kaisa post aur sticker save hai\n\n"
        "3️⃣ **Session Controls:**\n"
        "• `/startsession [channel_id]` - 6 rounds ka session abhi start karein\n"
        "• `/sendprepost [channel_id]` - Pre-session post turant test bhejein\n"
        "• `/sendpostpost [channel_id]` - End-session post turant test bhejein\n\n"
        "4️⃣ **Channel & Round Management:**\n"
        "• `/channels` - Configured channels list\n"
        "• `/addchannel <channel_id> <starting_round> [name]` - Naya channel jodein\n"
        "• `/delchannel <channel_id>` - Channel remove karein\n"
        "• `/randomround [on|off]` - Har session me random 3-digit start (100–994, 6 rounds +1) ON/OFF karein\n"
        "• `/setround <channel_id> <number>` - Round number reset/update karein\n"
        "• `/pause <channel_id>` / `/resume <channel_id>`\n"
    )
    await update.message.reply_text(help_text, parse_mode="Markdown")


async def preview_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    msg = update.effective_message
    config = load_config()
    if not is_admin(user_id, config):
        return

    await msg.reply_text("🔍 **1. Pre-Session Post (30 Min Pehle Jayega):**", parse_mode="Markdown")
    await send_custom_post(context.bot, msg.chat_id, config.get("pre_post"))

    await msg.reply_text("🔍 **2. Post-Session Post (Session Khatam Hone Ke Baad Jayega):**", parse_mode="Markdown")
    await send_custom_post(context.bot, msg.chat_id, config.get("post_post"))

    stickers = config.get("stickers", {})
    win_stk = stickers.get("win_sticker_id")
    loss_stk = stickers.get("loss_sticker_id")

    await msg.reply_text("🔍 **3. WIN Sticker (80% Chance):**", parse_mode="Markdown")
    if win_stk:
        try:
            await context.bot.send_sticker(chat_id=msg.chat_id, sticker=win_stk)
        except Exception:
            await msg.reply_text("⚠️ Win sticker ID invalid hai.")
    else:
        await msg.reply_text("*(Default text fallback set hai, abhi sticker save nahi kiya)*")

    await msg.reply_text("🔍 **4. LOSS Sticker (20% Chance):**", parse_mode="Markdown")
    if loss_stk:
        try:
            await context.bot.send_sticker(chat_id=msg.chat_id, sticker=loss_stk)
        except Exception:
            await msg.reply_text("⚠️ Loss sticker ID invalid hai.")
    else:
        await msg.reply_text("*(Default text fallback set hai, abhi sticker save nahi kiya)*")


async def set_prepost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    # Check if admin replied to a message
    reply = update.message.reply_to_message
    if reply:
        data = extract_message_data(reply)
        config["pre_post"] = data
        save_config(config)
        await update.message.reply_text("✅ Replied message ko **PRE-SESSION POST** set kar diya gaya hai! (10:30 AM & 10:30 PM par jayega)", parse_mode="Markdown")
        return

    _admin_waiting_state[user_id] = "waiting_for_prepost"
    await update.message.reply_text(
        "📩 **Pre-Session Post Setup Mode ON:**\n\n"
        "Ab aap jo bhi message (Text, Photo with caption, ya Forwarded message) yahan bhejenge, "
        "wo prediction shuru hone ke **30 minutes pehle** automatically channel me jayega.\n\n"
        "*(Cancel karne ke liye /cancel likhein)*",
        parse_mode="Markdown"
    )


async def set_postpost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    reply = update.message.reply_to_message
    if reply:
        data = extract_message_data(reply)
        config["post_post"] = data
        save_config(config)
        await update.message.reply_text("✅ Replied message ko **POST-SESSION POST** set kar diya gaya hai! (Session ke baad jayega)", parse_mode="Markdown")
        return

    _admin_waiting_state[user_id] = "waiting_for_postpost"
    await update.message.reply_text(
        "📩 **Post-Session Post Setup Mode ON:**\n\n"
        "Ab aap jo bhi message bhejenge, wo 6 rounds poore hone ke baad automatically channel me send hoga.\n\n"
        "*(Cancel karne ke liye /cancel likhein)*",
        parse_mode="Markdown"
    )


async def set_winsticker_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    reply = update.message.reply_to_message
    if reply and reply.sticker:
        config["stickers"]["win_sticker_id"] = reply.sticker.file_id
        save_config(config)
        await update.message.reply_text("✅ WIN Sticker successfully save ho gaya! (80% Win rate)", parse_mode="Markdown")
        return

    _admin_waiting_state[user_id] = "waiting_for_winsticker"
    await update.message.reply_text("🎯 Kripya apna **WIN Sticker** yahan bhejein jise aap channel me bhejna chahte hain.\n*(Cancel ke liye /cancel)*")


async def set_losssticker_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    reply = update.message.reply_to_message
    if reply and reply.sticker:
        config["stickers"]["loss_sticker_id"] = reply.sticker.file_id
        save_config(config)
        await update.message.reply_text("✅ LOSS Sticker successfully save ho gaya! (20% Loss rate)", parse_mode="Markdown")
        return

    _admin_waiting_state[user_id] = "waiting_for_losssticker"
    await update.message.reply_text("❌ Kripya apna **LOSS Sticker** yahan bhejein jise aap channel me bhejna chahte hain.\n*(Cancel ke liye /cancel)*")


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    had_state = any(
        user_id in store
        for store in (_admin_waiting_state, _autopost_draft, _editpost_sessions)
    )
    _admin_waiting_state.pop(user_id, None)
    _autopost_draft.pop(user_id, None)
    _editpost_sessions.pop(user_id, None)

    active_job = _active_replace_tasks.get(user_id)
    if active_job and not active_job["task"].done():
        active_job["cancel_event"].set()
        had_state = True

    if had_state:
        await update.effective_message.reply_text("🚫 Active setup/scan cancel kar diya gaya.")
    else:
        await update.effective_message.reply_text("Koi active action nahi tha.")


# --- AUTO-POST MANAGER ---

def _find_autopost(config: dict, ap_id: int):
    for ap in config.get("auto_posts", []):
        if int(ap.get("id", -1)) == int(ap_id):
            return ap
    return None


async def render_autopost_list(target, config: dict, edit: bool = False):
    auto_posts = config.get("auto_posts", [])
    lines = ["📆 <b>Auto-Post Manager</b>\n"]
    keyboard = []

    if not auto_posts:
        lines.append("Abhi koi Auto-Post saved nahi hai.")
        lines.append("Neeche <b>➕ Add Auto-Post</b> dabayein ya <code>/autopost add</code> use karein.")
    else:
        for ap in auto_posts:
            ap_id = ap.get("id")
            status = "🟢 ACTIVE" if ap.get("is_active", True) else "🔴 PAUSED"
            times = ", ".join(ap.get("times") or []) or "Manual Only"
            preview = html.escape(_post_preview_label(ap))
            lines.append(
                f"<b>#{ap_id}. {html.escape(ap.get('name', f'Auto-Post #{ap_id}'))}</b> ({status})\n"
                f"• <b>Type:</b> <code>{html.escape(ap.get('type', 'text'))}</code> | <b>IST:</b> <code>{html.escape(times)}</code>\n"
                f"• <b>Preview:</b> {preview}\n"
            )
            keyboard.append([
                InlineKeyboardButton(
                    f"⚙️ Manage #{ap_id} ({times})",
                    callback_data=f"ap_manage_{ap_id}"
                )
            ])

    keyboard.append([InlineKeyboardButton("➕ Add New Auto-Post", callback_data="ap_add")])
    keyboard.append([InlineKeyboardButton("🔄 Refresh List", callback_data="ap_list")])
    markup = InlineKeyboardMarkup(keyboard)
    text = "\n".join(lines)

    if edit:
        await target.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    else:
        await target.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def render_autopost_menu(query, ap_id: int, config: dict):
    ap = _find_autopost(config, ap_id)
    if not ap:
        await query.edit_message_text("❌ Auto-Post nahi mila.")
        return

    status = "🟢 ACTIVE" if ap.get("is_active", True) else "🔴 PAUSED"
    times = ", ".join(ap.get("times") or []) or "Manual Only"
    preview = html.escape(_post_preview_label(ap, max_len=140))
    toggle_label = "⏸️ Pause" if ap.get("is_active", True) else "▶️ Resume"

    text = (
        f"⚙️ <b>Auto-Post #{ap_id}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Status:</b> {status}\n"
        f"• <b>Type:</b> <code>{html.escape(ap.get('type', 'text'))}</code>\n"
        f"• <b>Daily Times (IST):</b> <code>{html.escape(times)}</code>\n"
        f"• <b>Content:</b> {preview}\n"
    )
    keyboard = [
        [
            InlineKeyboardButton("🚀 Send Now", callback_data=f"ap_send_{ap_id}"),
            InlineKeyboardButton(toggle_label, callback_data=f"ap_toggle_{ap_id}")
        ],
        [
            InlineKeyboardButton("✏️ Edit Content", callback_data=f"ap_edit_content_{ap_id}"),
            InlineKeyboardButton("🔗 Replace Link", callback_data=f"ap_edit_link_{ap_id}")
        ],
        [
            InlineKeyboardButton("⏰ Change Times", callback_data=f"ap_edit_time_{ap_id}"),
            InlineKeyboardButton("🗑️ Delete", callback_data=f"ap_del_{ap_id}")
        ],
        [
            InlineKeyboardButton("🔙 Back to Auto-Posts", callback_data="ap_list")
        ]
    ]
    await query.edit_message_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard))


async def autopost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    msg = update.effective_message
    config = load_config()
    if not is_admin(user_id, config):
        return

    args = context.args or []
    if not args:
        await render_autopost_list(msg, config, edit=False)
        return

    sub = args[0].lower()

    if sub == "add":
        times_list = []
        if len(args) >= 2:
            times_list, err = parse_times_tokens(args[1:])
            if err:
                await msg.reply_text(err, parse_mode="Markdown")
                return

        reply = msg.reply_to_message
        if reply:
            post_data = extract_message_data(reply)
            if times_list:
                ap_id = _next_autopost_id(config)
                item = {
                    "id": ap_id,
                    "name": f"Auto-Post #{ap_id}",
                    **post_data,
                    "times": times_list,
                    "channels": [],
                    "is_active": True
                }
                config.setdefault("auto_posts", []).append(item)
                save_config(config)
                _reschedule_jobs(context.job_queue, config)
                await msg.reply_text(
                    f"✅ Auto-Post **#{ap_id}** save & schedule ho gaya (`{', '.join(times_list)}` IST)!",
                    parse_mode="Markdown"
                )
            else:
                _autopost_draft[user_id] = {"mode": "create", "post_data": post_data}
                _admin_waiting_state[user_id] = "waiting_for_autopost_times"
                await msg.reply_text(
                    "⏰ Ab daily IST timing bhejein (e.g. `14:00 20:00`) ya `skip` likhein (manual only).",
                    parse_mode="Markdown"
                )
            return

        _autopost_draft[user_id] = {"mode": "create", "times": times_list}
        _admin_waiting_state[user_id] = "waiting_for_autopost_media"
        await msg.reply_text(
            "📩 **New Auto-Post Setup:**\n"
            "Ab wo message (Text, Photo, Video, ya Sticker) bhejein ya forward karein jise Auto-Post karna hai.\n"
            "*(Cancel: /cancel)*",
            parse_mode="Markdown"
        )
        return

    if len(args) >= 2 and sub in ("send", "toggle", "del", "delete", "time", "times"):
        try:
            ap_id = int(args[1])
        except ValueError:
            await msg.reply_text("⚠️ Valid Auto-Post ID dalein (e.g. `/autopost send 1`).", parse_mode="Markdown")
            return

        ap = _find_autopost(config, ap_id)
        if not ap:
            await msg.reply_text(f"❌ Auto-Post `#{ap_id}` nahi mila.", parse_mode="Markdown")
            return

        if sub == "send":
            sent = await broadcast_autopost(context.bot, config, ap)
            if not sent:
                await msg.reply_text("⚠️ Koi active channel me post send nahi ho paya.")
                return
            links_txt = "\n".join(f"• {html.escape(s['link'])}" for s in sent)
            await msg.reply_text(f"🚀 <b>Auto-Post #{ap_id} bhej diya gaya!</b>\n\n{links_txt}", parse_mode="HTML")
            return

        if sub == "toggle":
            ap["is_active"] = not ap.get("is_active", True)
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            state_lbl = "ACTIVE 🟢" if ap["is_active"] else "PAUSED 🔴"
            await msg.reply_text(f"Auto-Post `#{ap_id}` ab **{state_lbl}** hai.", parse_mode="Markdown")
            return

        if sub in ("del", "delete"):
            config["auto_posts"] = [a for a in config.get("auto_posts", []) if int(a.get("id", -1)) != ap_id]
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            await msg.reply_text(f"🗑️ Auto-Post `#{ap_id}` delete kar diya gaya.", parse_mode="Markdown")
            return

        if sub in ("time", "times"):
            if len(args) < 3:
                await msg.reply_text("⚠️ Format: `/autopost time <id> <HH:MM> [HH:MM]`", parse_mode="Markdown")
                return
            new_times, err = parse_times_tokens(args[2:])
            if err:
                await msg.reply_text(err, parse_mode="Markdown")
                return
            ap["times"] = new_times
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            await msg.reply_text(f"⏰ Auto-Post `#{ap_id}` ka time update ho gaya: `{', '.join(new_times)}` IST", parse_mode="Markdown")
            return

    await msg.reply_text(
        "📆 **Auto-Post Commands:**\n"
        "• `/autopost` - List & manage panel\n"
        "• `/autopost add [HH:MM ...]` - Naya auto-post add karein\n"
        "• `/autopost send <id>` - Turant channels me bhejein\n"
        "• `/autopost time <id> <HH:MM ...>` - Timing badlein\n"
        "• `/autopost toggle <id>` - Pause / Resume\n"
        "• `/autopost del <id>` - Delete karein",
        parse_mode="Markdown"
    )


# --- LIVE CHANNEL POST EDITOR (/editpost & /editposts) ---

async def _load_edit_session_and_render(msg, bot, user_id: int, links: list, append: bool = False):
    if not links:
        await msg.reply_text("⚠️ Koi valid Telegram post link nahi mila (Example: `https://t.me/channel/123` ya `https://t.me/c/123456/78`).", parse_mode="Markdown")
        return

    existing_sess = _editpost_sessions.get(user_id) if append else None
    merged_links = list(existing_sess["links"]) if existing_sess else []
    seen = {(str(l["chat_id"]).lower(), l["message_id"]) for l in merged_links}
    for l in links:
        k = (str(l["chat_id"]).lower(), l["message_id"])
        if k not in seen:
            seen.add(k)
            merged_links.append(l)

    snapshots = dict(existing_sess["snapshots"]) if existing_sess else {}
    unique_urls = []
    seen_urls = set()

    notice_msg = None
    if len(merged_links) > 15:
        notice_msg = await msg.reply_text(f"⏳ {len(merged_links)} posts read ho rahe hain, kripya wait karein...")

    for l in merged_links:
        k = (str(l["chat_id"]).lower(), l["message_id"])
        if k not in snapshots:
            snapshots[k] = await fetch_post_snapshot(bot, user_id, l["chat_id"], l["message_id"])
            if len(merged_links) > 15:
                await asyncio.sleep(0.35)
        snap = snapshots[k]
        if snap.get("ok"):
            for u in snap.get("urls", []):
                if u not in seen_urls:
                    seen_urls.add(u)
                    unique_urls.append(u)

    if notice_msg:
        try:
            await notice_msg.delete()
        except Exception:
            pass

    _editpost_sessions[user_id] = {
        "links": merged_links,
        "snapshots": snapshots,
        "unique_urls": unique_urls,
        "selected_old_url": None,
        "step_idx": 0,
        "last_old": None,
        "last_new": None,
    }
    _admin_waiting_state.pop(user_id, None)

    readable_cnt = sum(1 for s in snapshots.values() if s.get("ok"))
    lines = [f"✏️ <b>Loaded {len(merged_links)} Post(s)</b> (Readable: {readable_cnt})\n"]

    for i, l in enumerate(merged_links[:10], start=1):
        k = (str(l["chat_id"]).lower(), l["message_id"])
        snap = snapshots[k]
        if snap.get("ok"):
            kind = "Media" if snap["is_media"] else "Text"
            prev = " ".join(snap["text"].split())[:80] or "(no caption)"
            lines.append(f"<b>{i}.</b> <code>{html.escape(l['label'])}</code> [{kind}]\n   {html.escape(prev)}")
        else:
            lines.append(f"<b>{i}.</b> <code>{html.escape(l['label'])}</code> ⚠️ Read failed ({html.escape(snap.get('error', 'unknown'))})")

    if len(merged_links) > 10:
        lines.append(f"<i>...aur {len(merged_links) - 10} aur posts</i>")

    if unique_urls:
        lines.append("\n🔗 <b>Posts me mile Links:</b>")
        for idx, u in enumerate(unique_urls[:5], start=1):
            lines.append(f"{idx}. <code>{html.escape(u)}</code>")

    keyboard = []
    for idx, u in enumerate(unique_urls[:5]):
        short_u = (u[:34] + "...") if len(u) > 37 else u
        keyboard.append([InlineKeyboardButton(f"🔗 Replace: {short_u}", callback_data=f"ep_pick_url_{idx}")])

    keyboard.append([
        InlineKeyboardButton("🔍 Find & Replace (old => new)", callback_data="ep_find_replace"),
        InlineKeyboardButton("📝 Replace Full Text", callback_data="ep_full_text")
    ])
    if len(merged_links) > 1:
        keyboard.append([InlineKeyboardButton("📋 Edit One-by-One", callback_data="ep_step_by_step")])
    keyboard.append([
        InlineKeyboardButton("➕ Add More Links", callback_data="ep_add_more"),
        InlineKeyboardButton("❌ Cancel", callback_data="ep_cancel")
    ])

    await msg.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard))


async def _run_bulk_replace(msg, bot, user_id: int, old_str: str, new_str: str):
    sess = _editpost_sessions.get(user_id)
    if not sess:
        await msg.reply_text("⚠️ Edit session expire ho gaya. Dubara `/editposts` run karein.", parse_mode="Markdown")
        return

    updated, unchanged, skipped, failed = 0, 0, 0, 0
    report = []

    for l in sess["links"]:
        k = (str(l["chat_id"]).lower(), l["message_id"])
        snap = sess["snapshots"].get(k, {})
        if not snap.get("ok"):
            failed += 1
            report.append(f"❌ <code>{html.escape(l['label'])}</code>: post read nahi ho paya ({html.escape(snap.get('error', 'error'))})")
            continue

        new_text, new_entities, text_changed = replace_with_entities(
            snap["text"], snap["entities"], old_str, new_str
        )
        new_markup, markup_changed = replace_reply_markup_urls(
            snap.get("reply_markup"), old_str, new_str
        )
        if not text_changed and not markup_changed:
            skipped += 1
            report.append(f"⏭️ <code>{html.escape(l['label'])}</code>: match nahi mila")
            continue

        ok, note = await apply_post_edit(
            bot,
            l["chat_id"],
            l["message_id"],
            new_text,
            is_media=snap["is_media"],
            entities=new_entities,
            reply_markup=new_markup if snap.get("reply_markup") is not None else None,
            markup_only=(markup_changed and not text_changed)
        )
        if ok:
            if note == "unchanged":
                unchanged += 1
                report.append(f"⏭️ <code>{html.escape(l['label'])}</code>: already same")
            else:
                updated += 1
                snap["text"] = new_text
                snap["entities"] = new_entities or []
                snap["reply_markup"] = new_markup
                snap["urls"] = extract_urls_from_snapshot(new_text, snap["entities"], reply_markup=new_markup)
                report.append(f"✅ <code>{html.escape(l['label'])}</code>: updated")
        else:
            failed += 1
            report.append(f"❌ <code>{html.escape(l['label'])}</code>: {html.escape(note)}")

        if len(sess["links"]) > 15:
            await asyncio.sleep(0.55)

    sess["last_old"] = old_str
    sess["last_new"] = new_str
    sess["unique_urls"] = []
    seen_u = set()
    for s in sess["snapshots"].values():
        if s.get("ok"):
            for u in s.get("urls", []):
                if u not in seen_u:
                    seen_u.add(u)
                    sess["unique_urls"].append(u)

    summary = (
        f"📊 <b>Bulk Edit Complete</b>\n"
        f"✅ Updated: <b>{updated}</b> | ⏭️ Skipped: <b>{skipped + unchanged}</b> | ❌ Failed: <b>{failed}</b>\n\n"
        + "\n".join(report[:15])
    )
    if len(report) > 15:
        summary += f"\n<i>...aur {len(report) - 15} aur posts</i>"

    keyboard = [
        [InlineKeyboardButton("🔄 Saved Auto-Posts & Pre-Post me bhi update karein", callback_data="ep_sync_saved")],
        [InlineKeyboardButton("✅ Done / Close", callback_data="ep_cancel")]
    ]
    await msg.reply_text(summary, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard))


async def _run_bulk_full_edit(msg, bot, user_id: int, new_text: str):
    sess = _editpost_sessions.get(user_id)
    if not sess:
        await msg.reply_text("⚠️ Edit session expire ho gaya. Dubara `/editposts` run karein.", parse_mode="Markdown")
        return

    updated, failed = 0, 0
    report = []
    for l in sess["links"]:
        k = (str(l["chat_id"]).lower(), l["message_id"])
        snap = sess["snapshots"].get(k, {})
        is_media = snap.get("is_media") if snap.get("ok") else None

        ok, note = await apply_post_edit(
            bot, l["chat_id"], l["message_id"], new_text, is_media=is_media
        )
        if ok:
            updated += 1
            if snap.get("ok"):
                snap["text"] = new_text
                snap["entities"] = []
                snap["urls"] = extract_urls_from_snapshot(new_text, [])
            report.append(f"✅ <code>{html.escape(l['label'])}</code>: {note}")
        else:
            failed += 1
            report.append(f"❌ <code>{html.escape(l['label'])}</code>: {html.escape(note)}")

    summary = (
        f"📊 <b>Full Text/Caption Update Complete</b>\n"
        f"✅ Updated: <b>{updated}</b> | ❌ Failed: <b>{failed}</b>\n\n"
        + "\n".join(report[:15])
    )
    await msg.reply_text(summary, parse_mode="HTML")


async def _show_step_prompt(msg, user_id: int):
    sess = _editpost_sessions.get(user_id)
    if not sess or sess["step_idx"] >= len(sess["links"]):
        _admin_waiting_state.pop(user_id, None)
        await msg.reply_text("🎉 Sabhi selected posts complete ho gaye!")
        return

    idx = sess["step_idx"]
    total = len(sess["links"])
    l = sess["links"][idx]
    k = (str(l["chat_id"]).lower(), l["message_id"])
    snap = sess["snapshots"].get(k, {})

    lines = [f"📋 <b>Post {idx + 1} / {total}:</b> <code>{html.escape(l['label'])}</code>\n"]
    if snap.get("ok"):
        prev = html.escape(snap["text"][:400] or "(no text/caption)")
        lines.append(f"<b>Current:</b>\n<pre>{prev}</pre>")
        urls = snap.get("urls", [])
        if len(urls) == 1:
            lines.append(f"🔗 Found 1 link: <code>{html.escape(urls[0])}</code>")
            lines.append("\nSirf <b>naya link</b> bhejein (auto-replace hoga), ya <code>old =&gt; new</code> likhein, ya poora naya text bhejein.")
        else:
            lines.append("\n<code>old =&gt; new</code> likhein ya poora naya text/caption bhejein.")
    else:
        lines.append("⚠️ Purana text read nahi ho paya — poora naya text/caption bhejein.")

    lines.append("<i>(Skip karne ke liye <code>skip</code> likhein, rokne ke liye /cancel)</i>")
    _admin_waiting_state[user_id] = "waiting_for_editpost_step"
    await msg.reply_text("\n".join(lines), parse_mode="HTML")


async def channel_post_tracker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Automatically records new/edited channel message IDs and URLs so private channels stay indexed too."""
    post = update.channel_post or update.edited_channel_post
    if post and getattr(post, "chat", None):
        txt = getattr(post, "caption", None) or getattr(post, "text", None) or ""
        ents = getattr(post, "caption_entities", None) or getattr(post, "entities", None) or []
        urls = extract_urls_from_snapshot(txt, ents, reply_markup=getattr(post, "reply_markup", None))
        record_tracked_post(post.chat.id, post.message_id, urls=urls)
        if getattr(post.chat, "username", None):
            record_tracked_post(f"@{post.chat.username}", post.message_id, urls=urls)


def _count_saved_config_matches(config: dict, old_str: str) -> int:
    if not old_str:
        return 0
    cnt = 0
    for key in ("pre_post", "post_post"):
        p = config.get(key) or {}
        if old_str in (p.get("text") or "") or old_str in (p.get("caption") or ""):
            cnt += 1
    for ap in config.get("auto_posts", []):
        if old_str in (ap.get("text") or "") or old_str in (ap.get("caption") or ""):
            cnt += 1
    for ch in config.get("channels", []):
        for key in ("pre_post", "post_post"):
            p = ch.get(key) or {}
            if old_str in (p.get("text") or "") or old_str in (p.get("caption") or ""):
                cnt += 1
    return cnt


async def _run_global_link_replace(msg, bot, user_id: int, config: dict, old_link: str, new_link: str):
    existing = _active_replace_tasks.get(user_id)
    if existing and not existing["task"].done():
        await msg.reply_text("⏳ Ek full-channel scan already chal raha hai. Rokne ke liye /cancel bhejein.")
        return

    status_msg = await msg.reply_text(
        f"🔎 <b>Poora channel scan start ho raha hai...</b>\n"
        f"• <b>1st (Existing):</b> <code>{html.escape(old_link)}</code>\n"
        f"• <b>2nd (New):</b> <code>{html.escape(new_link)}</code>\n\n"
        f"<i>(Har channel ki #1 se latest post tak check hoga. Rokne ke liye /cancel)</i>",
        parse_mode="HTML"
    )

    cancel_event = asyncio.Event()

    async def _progress_cb(progress_html: str):
        try:
            await status_msg.edit_text(
                f"{progress_html}\n\n"
                f"• <b>1st:</b> <code>{html.escape(old_link[:60])}</code>\n"
                f"• <b>2nd:</b> <code>{html.escape(new_link[:60])}</code>\n"
                f"<i>(Rokne ke liye /cancel)</i>",
                parse_mode="HTML"
            )
        except Exception:
            pass

    async def _job():
        try:
            res = await discover_and_replace_link_across_channels(
                bot,
                config,
                user_id,
                old_link,
                new_link,
                progress_cb=_progress_cb,
                cancel_check=cancel_event.is_set
            )
            _editpost_sessions[user_id] = {
                "links": [],
                "snapshots": {},
                "unique_urls": [],
                "last_old": old_link,
                "last_new": new_link,
            }

            title = "🛑 <b>Link Replacement Cancelled</b>" if res.get("cancelled") else "📊 <b>Full-Channel Link Replacement Complete</b>"
            lines = [
                title,
                f"📢 Channels: <b>{res['channels_scanned']}</b> | Total Posts Scanned: <b>{res.get('posts_scanned', 0)}</b> | Matches: <b>{res['candidates_checked']}</b>",
                f"✅ Updated: <b>{res['updated']}</b> | ⏭️ Same: <b>{res['unchanged']}</b> | ❌ Failed: <b>{res['failed']}</b>",
            ]
            if res.get("private_channels"):
                priv_lbl = ", ".join(html.escape(p) for p in res["private_channels"])
                lines.append(
                    f"\n🔒 <i>Private channel ({priv_lbl}) me Telegram sirf tracked/pinned posts hi dikhata hai; "
                    f"purane private posts ke liye <code>https://t.me/c/channel_id/1-500</code> range link bhej sakte hain.</i>"
                )

            details = res.get("details") or []
            if details:
                lines.append("")
                for d in details[:25]:
                    lines.append(html.escape(d))
                if len(details) > 25:
                    lines.append(f"<i>...aur {len(details) - 25} aur posts updated/checked (neeche next message dekhein)</i>")
            elif res["updated"] == 0 and res["failed"] == 0:
                lines.append(
                    "\n⚠️ Channel ke kisi bhi post me yeh 1st link nahi mila.\n"
                    "<i>(Check karein ki 1st link exact match ho; agar private/custom post ho toh <code>https://t.me/...</code> link bhej kar edit kar sakte hain.)</i>"
                )

            saved_matches = _count_saved_config_matches(config, old_link)
            keyboard = []
            if saved_matches > 0:
                lines.append(f"\n📌 Bot ke <b>{saved_matches}</b> saved post(s) (Pre-Post / Auto-Post) me bhi yeh 1st link mila hai.")
                keyboard.append([InlineKeyboardButton(f"🔄 Saved Posts ({saved_matches}) me bhi update karein", callback_data="ep_sync_saved")])
            keyboard.append([InlineKeyboardButton("✅ Done / Close", callback_data="ep_cancel")])

            await msg.reply_text("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(keyboard))

            # If more than 25 posts were matched, send remaining links in chunks cleanly
            if len(details) > 25:
                chunk_lines = [html.escape(d) for d in details[25:100]]
                if len(details) > 100:
                    chunk_lines.append(f"<i>...total {len(details)} posts processed.</i>")
                await msg.reply_text("📋 <b>Remaining Posts:</b>\n" + "\n".join(chunk_lines), parse_mode="HTML")
        except Exception as e:
            logger.exception("Global link replace background job failed:")
            try:
                await msg.reply_text(f"❌ Scan/Edit me error aaya: {e}")
            except Exception:
                pass
        finally:
            cur = _active_replace_tasks.get(user_id)
            if cur and cur.get("cancel_event") is cancel_event:
                _active_replace_tasks.pop(user_id, None)

    task = asyncio.create_task(_job())
    _active_replace_tasks[user_id] = {"task": task, "cancel_event": cancel_event}
    return task


def _prompt_first_link_text() -> str:
    return (
        "🔗 <b>Link Replace Mode (1st Link → 2nd Link):</b>\n\n"
        "<b>1st Link bhejein</b> (Existing link jo abhi posts me hai):\n"
        "Example: <code>https://shreewin23.site/#/register?invitationCode=123</code>\n\n"
        "<i>(Tips: Aap ek saath dono links 2 lines par bhi bhej sakte hain, "
        "ya kisi specific post ke liye <code>https://t.me/channel/123</code> link bhi bhej sakte hain. Cancel: /cancel)</i>"
    )


async def editpost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    msg = update.effective_message
    config = load_config()
    if not is_admin(user_id, config):
        return

    raw_after_cmd = msg.text.split(None, 1)[1].strip() if msg.text and len(msg.text.split(None, 1)) > 1 else ""
    links = parse_telegram_post_links(raw_after_cmd)

    # Support quick one-liner on specific post: /editpost <t.me_link> <old> => <new>
    if len(links) == 1:
        cleaned = raw_after_cmd.replace(links[0]["url"], "", 1).strip()
        old_s, new_s = _split_replace_pair(cleaned)
        if old_s is not None:
            snap = await fetch_post_snapshot(context.bot, user_id, links[0]["chat_id"], links[0]["message_id"])
            if not snap.get("ok"):
                await msg.reply_text(f"❌ Post read nahi ho paya: {snap.get('error')}")
                return
            new_text, new_entities, changed = replace_with_entities(snap["text"], snap["entities"], old_s, new_s)
            if not changed:
                await msg.reply_text("⚠️ Is post me purana link/text nahi mila.")
                return
            ok, note = await apply_post_edit(
                context.bot, links[0]["chat_id"], links[0]["message_id"],
                new_text, is_media=snap["is_media"], entities=new_entities
            )
            if ok:
                await msg.reply_text(f"✅ Post `{links[0]['label']}` update ho gaya ({note})!", parse_mode="Markdown")
            else:
                await msg.reply_text(f"❌ Edit failed: {note}")
            return

    if links:
        await _load_edit_session_and_render(msg, context.bot, user_id, links, append=False)
        return

    if raw_after_cmd:
        old_s, new_s = _split_replace_pair(raw_after_cmd)
        if old_s is not None:
            await _run_global_link_replace(msg, context.bot, user_id, config, old_s, new_s)
            return
        parts = [p.strip() for p in raw_after_cmd.splitlines() if p.strip()]
        if len(parts) < 2:
            parts = [p.strip() for p in raw_after_cmd.split() if p.strip()]
        if len(parts) == 2:
            await _run_global_link_replace(msg, context.bot, user_id, config, parts[0], parts[1])
            return
        _editpost_sessions[user_id] = {"old_link": raw_after_cmd}
        _admin_waiting_state[user_id] = "waiting_for_global_new_link"
        await msg.reply_text(
            f"✅ <b>1st Link (Existing):</b>\n<code>{html.escape(raw_after_cmd)}</code>\n\n"
            "🔗 Ab <b>2nd Link bhejein</b> (Naya / Changing link jo iski jagah sabhi posts me lagana hai):",
            parse_mode="HTML"
        )
        return

    _editpost_sessions.pop(user_id, None)
    _admin_waiting_state[user_id] = "waiting_for_editpost_input"
    await msg.reply_text(_prompt_first_link_text(), parse_mode="HTML")


async def editposts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await editpost_command(update, context)


# --- ADMIN MESSAGE COLLECTOR (WHEN IN WAITING STATE) ---

async def admin_message_collector(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    msg = update.effective_message
    state = _admin_waiting_state.get(user_id)

    # If admin sends a sticker directly without command
    if msg.sticker and not state:
        _temp_sticker_cache[user_id] = msg.sticker.file_id
        keyboard = [
            [
                InlineKeyboardButton("💚 Set as WIN Sticker (80%)", callback_data="set_sticker_win"),
                InlineKeyboardButton("❤️ Set as LOSS Sticker (20%)", callback_data="set_sticker_loss")
            ]
        ]
        await msg.reply_text(
            "🎯 **Aapne Sticker bheja hai!**\nIse prediction result ke liye kaun sa sticker banana chahte hain?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return

    # If admin sends a post directly without command
    if (msg.photo or msg.video or msg.document or msg.animation or msg.text) and not state:
        _temp_post_cache[user_id] = extract_message_data(msg)
        keyboard = [
            [
                InlineKeyboardButton("📢 Pre-Post (30 min pehle)", callback_data="set_post_pre"),
                InlineKeyboardButton("🏁 End-Post (Session ke baad)", callback_data="set_post_end")
            ],
            [
                InlineKeyboardButton("📆 Save as Auto-Post", callback_data="set_post_autopost")
            ]
        ]
        await msg.reply_text(
            "📸 **Aapne Post bheja hai!**\nIse kahan lagana chahte hain?",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )
        return

    if not state:
        return

    if state == "waiting_for_prepost":
        data = extract_message_data(msg)
        config["pre_post"] = data
        save_config(config)
        del _admin_waiting_state[user_id]
        await msg.reply_text("✅ **Pre-Session Post** successfully set ho gaya!\nYeh post har session se **30 minutes pehle** automatically channels me post hoga. 🚀", parse_mode="Markdown")

    elif state == "waiting_for_postpost":
        data = extract_message_data(msg)
        config["post_post"] = data
        save_config(config)
        del _admin_waiting_state[user_id]
        await msg.reply_text("✅ **Post-Session Post** successfully set ho gaya!\nYeh post 6 rounds poore hone ke baad channel me send hoga. 🎉", parse_mode="Markdown")

    elif state == "waiting_for_winsticker":
        if msg.sticker:
            config["stickers"]["win_sticker_id"] = msg.sticker.file_id
            save_config(config)
            del _admin_waiting_state[user_id]
            await msg.reply_text("✅ **WIN Sticker** save ho gaya! (80% Win rate applied) 💚", parse_mode="Markdown")
        else:
            await msg.reply_text("⚠️ Kripya valid Telegram sticker bhejein. (/cancel to abort)")

    elif state == "waiting_for_losssticker":
        if msg.sticker:
            config["stickers"]["loss_sticker_id"] = msg.sticker.file_id
            save_config(config)
            del _admin_waiting_state[user_id]
            await msg.reply_text("✅ **LOSS Sticker** save ho gaya! (20% Loss rate applied) ❤️", parse_mode="Markdown")
        else:
            await msg.reply_text("⚠️ Kripya valid Telegram sticker bhejein. (/cancel to abort)")

    elif state == "waiting_for_autopost_media":
        post_data = extract_message_data(msg)
        draft = _autopost_draft.get(user_id) or {"mode": "create"}
        preset_times = draft.get("times") or []
        if preset_times:
            ap_id = _next_autopost_id(config)
            config.setdefault("auto_posts", []).append({
                "id": ap_id,
                "name": f"Auto-Post #{ap_id}",
                **post_data,
                "times": preset_times,
                "channels": [],
                "is_active": True
            })
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            _admin_waiting_state.pop(user_id, None)
            _autopost_draft.pop(user_id, None)
            await msg.reply_text(f"✅ Auto-Post **#{ap_id}** save & schedule ho gaya (`{', '.join(preset_times)}` IST)!", parse_mode="Markdown")
        else:
            draft["post_data"] = post_data
            _autopost_draft[user_id] = draft
            _admin_waiting_state[user_id] = "waiting_for_autopost_times"
            await msg.reply_text(
                "⏰ Ab is Auto-Post ka **daily IST time** bhejein (24-hour format):\n"
                "Example: `14:00 20:00` ya sirf `16:30`\n"
                "*(Agar sirf manual bhejna ho toh `skip` likhein)*",
                parse_mode="Markdown"
            )

    elif state == "waiting_for_autopost_times":
        raw = (msg.text or "").strip()
        if raw.lower() == "skip":
            times_list = []
        else:
            times_list, err = parse_times_tokens(raw.split())
            if err:
                await msg.reply_text(err, parse_mode="Markdown")
                return

        draft = _autopost_draft.get(user_id) or {}
        if draft.get("mode") == "edit_time":
            ap_id = draft.get("ap_id")
            ap = _find_autopost(config, ap_id)
            if not ap:
                _admin_waiting_state.pop(user_id, None)
                _autopost_draft.pop(user_id, None)
                await msg.reply_text("❌ Auto-Post nahi mila.")
                return
            ap["times"] = times_list
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            _admin_waiting_state.pop(user_id, None)
            _autopost_draft.pop(user_id, None)
            t_lbl = ", ".join(times_list) if times_list else "Manual Only"
            await msg.reply_text(f"✅ Auto-Post `#{ap_id}` ka time update ho gaya: `{t_lbl}` IST", parse_mode="Markdown")
        else:
            post_data = draft.get("post_data")
            if not post_data:
                _admin_waiting_state.pop(user_id, None)
                await msg.reply_text("⚠️ Draft expire ho gaya. Dubara `/autopost add` karein.", parse_mode="Markdown")
                return
            ap_id = _next_autopost_id(config)
            config.setdefault("auto_posts", []).append({
                "id": ap_id,
                "name": f"Auto-Post #{ap_id}",
                **post_data,
                "times": times_list,
                "channels": [],
                "is_active": True
            })
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            _admin_waiting_state.pop(user_id, None)
            _autopost_draft.pop(user_id, None)
            t_lbl = ", ".join(times_list) if times_list else "Manual Only"
            await msg.reply_text(f"✅ Auto-Post **#{ap_id}** save ho gaya! Schedule: `{t_lbl}` IST 🚀", parse_mode="Markdown")

    elif state == "waiting_for_autopost_edit_content":
        draft = _autopost_draft.get(user_id) or {}
        ap_id = draft.get("ap_id")
        ap = _find_autopost(config, ap_id)
        if not ap:
            _admin_waiting_state.pop(user_id, None)
            _autopost_draft.pop(user_id, None)
            await msg.reply_text("❌ Auto-Post nahi mila.")
            return
        new_data = extract_message_data(msg)
        for k in ("type", "file_id", "caption", "text"):
            ap[k] = new_data.get(k)
        save_config(config)
        _admin_waiting_state.pop(user_id, None)
        _autopost_draft.pop(user_id, None)
        await msg.reply_text(f"✅ Auto-Post `#{ap_id}` ka content update ho gaya!", parse_mode="Markdown")

    elif state == "waiting_for_autopost_edit_link":
        draft = _autopost_draft.get(user_id) or {}
        ap_id = draft.get("ap_id")
        ap = _find_autopost(config, ap_id)
        raw = (msg.text or "").strip()
        if not ap or not raw:
            await msg.reply_text("⚠️ Valid text/link bhejein (/cancel to abort).")
            return
        old_s, new_s = _split_replace_pair(raw)
        if old_s is None:
            field_val = ap.get("text") or ap.get("caption") or ""
            urls = extract_urls_from_snapshot(field_val, None)
            if len(urls) == 1:
                old_s, new_s = urls[0], raw
            else:
                await msg.reply_text("⚠️ Is post me ek se zyada ya 0 links hain. Format likhein: `purana_link => naya_link`", parse_mode="Markdown")
                return
        changed = False
        for field in ("text", "caption"):
            if isinstance(ap.get(field), str) and old_s in ap[field]:
                ap[field] = ap[field].replace(old_s, new_s)
                changed = True
        if not changed:
            await msg.reply_text("⚠️ Auto-Post me purana link/text match nahi hua.")
            return
        save_config(config)
        _admin_waiting_state.pop(user_id, None)
        _autopost_draft.pop(user_id, None)
        await msg.reply_text(f"✅ Auto-Post `#{ap_id}` me link update ho gaya!", parse_mode="Markdown")

    elif state == "waiting_for_editpost_input":
        raw = (msg.text or msg.caption or "").strip()
        post_refs = _extract_post_refs_from_message(msg)
        if post_refs:
            await _load_edit_session_and_render(msg, context.bot, user_id, post_refs, append=False)
            return

        old_s, new_s = _split_replace_pair(raw)
        if old_s is not None:
            _admin_waiting_state.pop(user_id, None)
            await _run_global_link_replace(msg, context.bot, user_id, config, old_s, new_s)
            return

        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if len(lines) == 2:
            _admin_waiting_state.pop(user_id, None)
            await _run_global_link_replace(msg, context.bot, user_id, config, lines[0], lines[1])
            return

        tokens = [t.strip() for t in raw.split() if t.strip()]
        if len(tokens) == 2:
            _admin_waiting_state.pop(user_id, None)
            await _run_global_link_replace(msg, context.bot, user_id, config, tokens[0], tokens[1])
            return

        if not raw:
            await msg.reply_text("⚠️ Valid 1st link bhejein (/cancel to abort).")
            return

        _editpost_sessions[user_id] = {"old_link": raw}
        _admin_waiting_state[user_id] = "waiting_for_global_new_link"
        await msg.reply_text(
            f"✅ <b>1st Link (Existing):</b>\n<code>{html.escape(raw)}</code>\n\n"
            "🔗 Ab <b>2nd Link bhejein</b> (Naya / Changing link jo 1st link ki jagah sabhi posts me lagana hai):",
            parse_mode="HTML"
        )

    elif state == "waiting_for_global_new_link":
        new_link = (msg.text or msg.caption or "").strip()
        sess = _editpost_sessions.get(user_id) or {}
        old_link = sess.get("old_link")
        if not old_link or not new_link:
            await msg.reply_text("⚠️ Valid 2nd link bhejein (/cancel to abort).")
            return
        _admin_waiting_state.pop(user_id, None)
        await _run_global_link_replace(msg, context.bot, user_id, config, old_link, new_link)

    elif state == "waiting_for_editpost_links":
        links = _extract_post_refs_from_message(msg)
        await _load_edit_session_and_render(msg, context.bot, user_id, links, append=False)

    elif state == "waiting_for_editpost_add_links":
        links = _extract_post_refs_from_message(msg)
        await _load_edit_session_and_render(msg, context.bot, user_id, links, append=True)

    elif state == "waiting_for_editpost_new_url":
        new_url = (msg.text or "").strip()
        sess = _editpost_sessions.get(user_id) or {}
        old_url = sess.get("selected_old_url")
        if not old_url or not new_url:
            await msg.reply_text("⚠️ Valid naya link bhejein (/cancel to abort).")
            return
        _admin_waiting_state.pop(user_id, None)
        await _run_bulk_replace(msg, context.bot, user_id, old_url, new_url)

    elif state == "waiting_for_editpost_find_replace":
        old_s, new_s = _split_replace_pair(msg.text or "")
        if old_s is None:
            await msg.reply_text("⚠️ Format galat hai. Aise bhejein:\n`purana_link => naya_link`", parse_mode="Markdown")
            return
        _admin_waiting_state.pop(user_id, None)
        await _run_bulk_replace(msg, context.bot, user_id, old_s, new_s)

    elif state == "waiting_for_editpost_full":
        new_text = msg.text or msg.caption or ""
        if not new_text:
            await msg.reply_text("⚠️ Khali message send nahi ho sakta. Text/caption bhejein (/cancel).")
            return
        _admin_waiting_state.pop(user_id, None)
        await _run_bulk_full_edit(msg, context.bot, user_id, new_text)

    elif state == "waiting_for_editpost_step":
        sess = _editpost_sessions.get(user_id)
        if not sess:
            _admin_waiting_state.pop(user_id, None)
            await msg.reply_text("⚠️ Session expire ho gaya.")
            return
        raw = (msg.text or msg.caption or "").strip()
        if raw.lower() == "skip":
            sess["step_idx"] += 1
            await _show_step_prompt(msg, user_id)
            return

        idx = sess["step_idx"]
        l = sess["links"][idx]
        k = (str(l["chat_id"]).lower(), l["message_id"])
        snap = sess["snapshots"].get(k, {})

        old_s, new_s = _split_replace_pair(raw)
        if old_s is not None and snap.get("ok"):
            new_text, new_entities, changed = replace_with_entities(snap["text"], snap["entities"], old_s, new_s)
            if not changed:
                await msg.reply_text("⚠️ Is post me purana text match nahi hua. Dubara bhejein ya `skip` likhein.", parse_mode="Markdown")
                return
        elif snap.get("ok") and len(snap.get("urls", [])) == 1 and raw.startswith(("http://", "https://")) and " " not in raw:
            new_text, new_entities, _ = replace_with_entities(snap["text"], snap["entities"], snap["urls"][0], raw)
        else:
            new_text, new_entities = raw, None

        ok, note = await apply_post_edit(
            context.bot,
            l["chat_id"],
            l["message_id"],
            new_text,
            is_media=snap.get("is_media") if snap.get("ok") else None,
            entities=new_entities
        )
        if ok:
            if snap.get("ok"):
                snap["text"] = new_text
                snap["entities"] = new_entities or []
                snap["urls"] = extract_urls_from_snapshot(new_text, snap["entities"])
            await msg.reply_text(f"✅ Updated `{l['label']}` ({note})!", parse_mode="Markdown")
            sess["step_idx"] += 1
            await _show_step_prompt(msg, user_id)
        else:
            await msg.reply_text(f"❌ Edit failed on `{l['label']}`: {note}\nDubara bhejein ya `skip` likhein.", parse_mode="Markdown")


# --- SESSION TRIGGER COMMANDS ---

async def start_session_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    channels = [c for c in config.get("channels", []) if c.get("is_active", True)]
    if not channels:
        await update.message.reply_text("⚠️ Koi active channel nahi mila. `/channels` check karein ya `/addchannel` karein.")
        return

    if context.args:
        ch_id = context.args[0].strip()
        matched = find_channel(channels, ch_id)
        if matched:
            target_list = [matched]
        else:
            await update.message.reply_text(f"❌ Channel `{ch_id}` list me nahi mila.")
            return
    else:
        target_list = channels

    for ch in target_list:
        await update.message.reply_text(f"🚀 Channel `{ch['channel_id']}` ({ch.get('name', 'VIP')}) me 6-round session START ho raha hai...", parse_mode="Markdown")
        context.application.create_task(run_channel_session(context.bot, ch, config))


async def send_prepost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    channels = config.get("channels", [])
    if not channels:
        await update.message.reply_text("⚠️ Koi channel configure nahi hai.")
        return

    target_ch = channels[0]
    if context.args:
        ch = find_channel(channels, context.args[0])
        if ch:
            target_ch = ch

    await send_custom_post(context.bot, target_ch["channel_id"], config.get("pre_post"))
    await update.message.reply_text(f"📢 Pre-session post `{target_ch['channel_id']}` me bhej diya gaya!", parse_mode="Markdown")


async def send_postpost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    channels = config.get("channels", [])
    if not channels:
        await update.message.reply_text("⚠️ Koi channel configure nahi hai.")
        return

    target_ch = channels[0]
    if context.args:
        ch = find_channel(channels, context.args[0])
        if ch:
            target_ch = ch

    await send_custom_post(context.bot, target_ch["channel_id"], config.get("post_post"))
    await update.message.reply_text(f"🏁 End-session post `{target_ch['channel_id']}` me bhej diya gaya!", parse_mode="Markdown")


# --- CHANNEL MANAGEMENT ---

async def channels_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    channels = config.get("channels", [])
    if not channels:
        await update.effective_message.reply_text("Koi channel configure nahi hai. `/addchannel` se naya channel jodein.")
        return

    lines = ["📋 **Configured Channels List:**\n"]
    keyboard = []

    for i, ch in enumerate(channels):
        status = "🟢 ACTIVE" if ch.get("is_active", True) else "🔴 PAUSED"
        wr = f"{float(ch.get('win_rate', 0.8))*100:.0f}%" if ch.get("win_rate") is not None else "80% (Global)"
        eff = get_effective_channel_settings(ch, config)
        rmode = "🎲 Random 3-Digit" if eff["random_round_mode"] else "🎯 Manual"
        lines.append(
            f"**{i+1}. {ch.get('name', 'Channel')}**\n"
            f"• ID: `{ch.get('channel_id')}` | Status: {status}\n"
            f"• Game: `{ch.get('game_title', 'WINGO 30 SEC')}`\n"
            f"• Current Round: `{ch.get('current_round', 559)}` ({rmode})\n"
            f"• Win Rate: `{wr}`\n"
        )
        # Add button to customize this specific channel
        btn_text = f"⚙️ Customize: {ch.get('name', 'Channel')[:18]}"
        keyboard.append([InlineKeyboardButton(btn_text, callback_data=f"manage_ch_{i}")])

    keyboard.append([InlineKeyboardButton("➕ Add New Channel", callback_data="btn_help_addchannel")])
    reply_markup = InlineKeyboardMarkup(keyboard)

    if update.callback_query:
        await update.callback_query.edit_message_text("\n".join(lines), parse_mode="Markdown", reply_markup=reply_markup)
    else:
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown", reply_markup=reply_markup)


async def add_channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "⚠️ Format: `/addchannel <channel_id> [starting_round] [name]`\n"
            "Example: `/addchannel @my_channel 559 VIP Group`",
            parse_mode="Markdown"
        )
        return

    channel_id = args[0].strip()
    round_num = 559
    if len(args) >= 2:
        try:
            round_num = int(args[1])
        except ValueError:
            round_num = 559

    name = " ".join(args[2:]) if len(args) >= 3 else f"Channel ({channel_id})"

    channels = config.get("channels", [])
    existing = find_channel(channels, channel_id)

    if existing:
        existing["current_round"] = round_num
        existing["name"] = name
        existing["is_active"] = True
    else:
        new_ch = {
            "channel_id": channel_id,
            "name": name,
            "game_title": "WINGO 30 SEC",
            "interval_seconds": 30,
            "current_round": round_num,
            "pattern_mode": "smart",
            "is_active": True
        }
        channels.append(new_ch)

    config["channels"] = channels
    save_config(config)

    await update.message.reply_text(
        f"✅ Channel successfully add ho gaya!\n\n"
        f"• **Channel:** `{channel_id}`\n"
        f"• **Round Start:** {round_num}\n"
        f"• **Daily Schedule:** 11:00 AM & 11:00 PM (30 min pehle post) 🚀",
        parse_mode="Markdown"
    )


async def del_channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    if not context.args:
        await update.message.reply_text("⚠️ Format: `/delchannel <channel_id>`", parse_mode="Markdown")
        return

    channel_id = context.args[0].strip()
    channels = config.get("channels", [])
    ch = find_channel(channels, channel_id)

    if not ch:
        await update.message.reply_text(f"❌ Channel `{channel_id}` nahi mila.", parse_mode="Markdown")
        return

    channels = [c for c in channels if str(c.get("channel_id")).strip().lower() != channel_id.lower()]
    config["channels"] = channels
    save_config(config)
    await update.message.reply_text(f"🗑️ Channel `{channel_id}` remove kar diya gaya.", parse_mode="Markdown")


async def set_round_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    if len(context.args) < 2:
        await update.message.reply_text("⚠️ Format: `/setround <channel_id> <round_number>`", parse_mode="Markdown")
        return

    channel_id = context.args[0].strip()
    try:
        new_round = int(context.args[1])
    except ValueError:
        await update.message.reply_text("⚠️ Round number valid digit hona chahiye.")
        return

    ch = find_channel(config.get("channels", []), channel_id)
    if not ch:
        await update.message.reply_text(f"❌ Channel `{channel_id}` nahi mila.", parse_mode="Markdown")
        return

    ch["current_round"] = new_round
    save_config(config)
    eff = get_effective_channel_settings(ch, config)
    mode_note = (
        "\n\nℹ️ *Note: Abhi Random 3-Digit Mode ON hai (har session me naya 100–994 number lega). Fixed number se chalane ke liye `/randomround off` karein.*"
        if eff["random_round_mode"]
        else ""
    )
    await update.message.reply_text(f"🎯 Channel `{ch.get('name')}` ka round number set kar diya gaya: **{new_round}**{mode_note}", parse_mode="Markdown")


async def random_round_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    args = context.args or []
    if not args:
        is_on = _get_global_random_round_mode(config)
        ch_lines = []
        for c in config.get("channels", []):
            eff = get_effective_channel_settings(c, config)
            ch_lines.append(f"• `{c.get('name')}` (`{c.get('channel_id')}`): {'🎲 ON' if eff['random_round_mode'] else '🎯 OFF'}")
        body = (
            "🎲 **Random 3-Digit Round Mode**\n\n"
            f"• **Global Status:** {'🟢 ON (100–994 se start, 6 rounds continuously +1)' if is_on else '🔴 OFF (Manual `/setround`)'}\n"
            + ("\n**Channels:**\n" + "\n".join(ch_lines) + "\n" if ch_lines else "\n")
            + "\n**Commands:**\n• `/randomround on` ya `/randomround off` (Global)\n• `/randomround <channel_id> on|off|auto` (Per-channel)"
        )
        kb = [[InlineKeyboardButton("🔴 Global OFF Karein" if is_on else "🟢 Global ON Karein", callback_data="btn_toggle_random_global")]]
        await update.message.reply_text(body, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
        return

    first_low = args[0].lower()
    if first_low in ("on", "off", "true", "false", "enable", "disable"):
        enabled = first_low in ("on", "true", "enable")
        config.setdefault("session_settings", {})["random_round_mode"] = enabled
        save_config(config)
        msg = (
            "🎲 **Random 3-Digit Mode ON!** Ab har session random 3-digit (`100–994`) se start hoke lagatar 6 rounds `+1` chalega."
            if enabled
            else "🎯 **Random 3-Digit Mode OFF!** Ab sessions `/setround` ke number se chalenge."
        )
        await update.message.reply_text(msg, parse_mode="Markdown")
        return

    if len(args) >= 2:
        ch = find_channel(config.get("channels", []), args[0].strip())
        if not ch:
            await update.message.reply_text(f"❌ Channel `{args[0]}` nahi mila.", parse_mode="Markdown")
            return
        val_low = args[1].lower()
        if val_low in ("auto", "global"):
            ch.pop("random_round_mode", None)
            save_config(config)
            await update.message.reply_text(f"🌐 Channel `{ch.get('name')}` ab Global Random Round setting use karega.", parse_mode="Markdown")
            return
        if val_low in ("on", "off", "true", "false"):
            enabled = val_low in ("on", "true")
            ch["random_round_mode"] = enabled
            save_config(config)
            await update.message.reply_text(
                f"{'🎲' if enabled else '🎯'} Channel `{ch.get('name')}` me Random 3-Digit Mode **{'ON' if enabled else 'OFF'}** kar diya gaya.",
                parse_mode="Markdown"
            )
            return

    await update.message.reply_text("⚠️ Format:\n• `/randomround on` ya `/randomround off`\n• `/randomround <channel_id> on|off|auto`", parse_mode="Markdown")


async def set_winrate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    if len(context.args) < 2:
        await update.message.reply_text("⚠️ Format: `/setwinrate <channel_id> <percentage>`\nExample: `/setwinrate -1003808999105 85` (for 85% Win rate)", parse_mode="Markdown")
        return

    channel_id = context.args[0].strip()
    try:
        pct = float(context.args[1].replace("%", "").strip())
        if not (10 <= pct <= 100):
            await update.message.reply_text("⚠️ Win rate 10% se 100% ke beech hona chahiye.")
            return
        rate = pct / 100.0
    except ValueError:
        await update.message.reply_text("⚠️ Percentage number me dalein (e.g. 80, 85, 90).")
        return

    ch = find_channel(config.get("channels", []), channel_id)
    if not ch:
        await update.message.reply_text(f"❌ Channel `{channel_id}` nahi mila.", parse_mode="Markdown")
        return

    ch["win_rate"] = rate
    save_config(config)
    await update.message.reply_text(f"🎲 Channel `{ch.get('name')}` ka Win Rate set ho gaya: **{pct:.0f}%**!", parse_mode="Markdown")


async def set_gametitle_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    if len(context.args) < 2:
        await update.message.reply_text("⚠️ Format: `/setgametitle <channel_id> <title>`\nExample: `/setgametitle -1003808999105 WINGO 1 MIN`", parse_mode="Markdown")
        return

    channel_id = context.args[0].strip()
    new_title = " ".join(context.args[1:]).strip()

    ch = find_channel(config.get("channels", []), channel_id)
    if not ch:
        await update.message.reply_text(f"❌ Channel `{channel_id}` nahi mila.", parse_mode="Markdown")
        return

    ch["game_title"] = new_title
    save_config(config)
    await update.message.reply_text(f"🎮 Channel `{ch.get('name')}` ka Game Title update ho gaya: **{new_title}**!", parse_mode="Markdown")


async def render_channel_menu(query, ch_idx: int, config: dict):
    channels = config.get("channels", [])
    if ch_idx >= len(channels):
        await query.edit_message_text("❌ Channel nahi mila.")
        return
    ch = channels[ch_idx]
    eff = get_effective_channel_settings(ch, config)
    status = "🟢 ACTIVE" if ch.get("is_active", True) else "🔴 PAUSED"
    wr = f"{float(ch.get('win_rate', 0.8))*100:.0f}%" if ch.get("win_rate") is not None else "80% (Global Default)"
    if ch.get("random_round_mode") is not None:
        rnd_mode_str = "🎲 Random 3-Digit ON (Custom)" if ch["random_round_mode"] else "🎯 Manual /setround (Custom)"
    else:
        rnd_mode_str = "🎲 Random 3-Digit ON (Global)" if eff["random_round_mode"] else "🎯 Manual /setround (Global)"
    custom_pre = "✅ Custom Set" if ch.get("pre_post") else "🌐 Global Default"
    custom_end = "✅ Custom Set" if ch.get("post_post") else "🌐 Global Default"
    custom_stk = "✅ Custom Set" if ch.get("stickers") else "🌐 Global Default"

    text = (
        f"⚙️ **Channel Settings:** `{ch.get('name')}`\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"• **Channel ID:** `{ch.get('channel_id')}`\n"
        f"• **Status:** {status}\n"
        f"• **Game Title:** `{ch.get('game_title', 'WINGO 30 SEC')}`\n"
        f"• **Current Round:** `{ch.get('current_round', 559)}`\n"
        f"• **Round Mode:** {rnd_mode_str}\n"
        f"• **Win Rate:** `{wr}`\n"
        f"• **Pre-Post (30m):** {custom_pre}\n"
        f"• **End-Post:** {custom_end}\n"
        f"• **Stickers:** {custom_stk}\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"👇 *Neeche button se is channel ko customize karein:*"
    )

    toggle_btn_text = "⏸️ Pause Channel" if ch.get("is_active", True) else "▶️ Resume Channel"
    rnd_btn_text = "🎲 Random 3-Digit: ON" if eff["random_round_mode"] else "🎯 Random 3-Digit: OFF"
    keyboard = [
        [
            InlineKeyboardButton("🎯 Set Round", callback_data=f"ch_action_round_{ch_idx}"),
            InlineKeyboardButton(rnd_btn_text, callback_data=f"ch_action_random_{ch_idx}")
        ],
        [
            InlineKeyboardButton("🎲 Set Win Rate", callback_data=f"ch_action_winrate_{ch_idx}"),
            InlineKeyboardButton("🎮 Game Title", callback_data=f"ch_action_game_{ch_idx}")
        ],
        [
            InlineKeyboardButton("🚀 Run Session Now", callback_data=f"ch_action_run_{ch_idx}"),
            InlineKeyboardButton(toggle_btn_text, callback_data=f"ch_action_toggle_{ch_idx}")
        ],
        [
            InlineKeyboardButton("🔙 Back to Channels", callback_data="btn_list_channels")
        ]
    ]
    await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))


async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    if not context.args:
        await update.message.reply_text("⚠️ Format: `/pause <channel_id>`", parse_mode="Markdown")
        return

    ch = find_channel(config.get("channels", []), context.args[0].strip())
    if not ch:
        await update.message.reply_text("❌ Channel nahi mila.")
        return

    ch["is_active"] = False
    save_config(config)
    await update.message.reply_text(f"⏸️ Channel `{ch['channel_id']}` pause kar diya gaya hai.")


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        return

    if not context.args:
        await update.message.reply_text("⚠️ Format: `/resume <channel_id>`", parse_mode="Markdown")
        return

    ch = find_channel(config.get("channels", []), context.args[0].strip())
    if not ch:
        await update.message.reply_text("❌ Channel nahi mila.")
        return

    ch["is_active"] = True
    save_config(config)
    await update.message.reply_text(f"▶️ Channel `{ch['channel_id']}` resume kar diya gaya hai.")


# --- BUTTON CALLBACK HANDLER ---

async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user_id = update.effective_user.id
    config = load_config()
    if not is_admin(user_id, config):
        await query.edit_message_text("⛔ Unauthorized.")
        return

    data = query.data

    if data == "btn_start_session":
        channels = [c for c in config.get("channels", []) if c.get("is_active", True)]
        if not channels:
            await query.message.reply_text("Pehle `/addchannel` karein.")
            return
        for ch in channels:
            await query.message.reply_text(f"🚀 Channel `{ch['channel_id']}` ({ch.get('name', 'VIP')}) me 6-round session START kiya ja raha hai...", parse_mode="Markdown")
            context.application.create_task(run_channel_session(context.bot, ch, config))

    elif data == "btn_send_prepost":
        channels = [c for c in config.get("channels", []) if c.get("is_active", True)]
        if not channels:
            await query.message.reply_text("Pehle channel add karein.")
            return
        for ch in channels:
            await send_custom_post(context.bot, ch["channel_id"], config.get("pre_post"))
            await query.message.reply_text(f"📢 Pre-session post `{ch['channel_id']}` me bhej diya gaya!", parse_mode="Markdown")

    elif data == "btn_autopost":
        await render_autopost_list(query.message, config, edit=False)

    elif data == "btn_editposts":
        _editpost_sessions.pop(user_id, None)
        _admin_waiting_state[user_id] = "waiting_for_editpost_input"
        await query.message.reply_text(_prompt_first_link_text(), parse_mode="HTML")

    elif data == "btn_preview":
        await preview_command(update, context)

    elif data == "btn_status":
        await status_command(update, context)

    elif data == "btn_list_channels":
        await channels_command(update, context)

    elif data == "btn_pause_all":
        for ch in config.get("channels", []):
            ch["is_active"] = False
        save_config(config)
        await query.message.reply_text("⏸️ Sabhi channels pause kar diye gaye hain.")

    elif data == "btn_resume_all":
        for ch in config.get("channels", []):
            ch["is_active"] = True
        save_config(config)
        await query.message.reply_text("▶️ Sabhi channels resume kar diye gaye hain.")

    elif data == "btn_toggle_random_round":
        next_val = not _get_global_random_round_mode(config)
        config.setdefault("session_settings", {})["random_round_mode"] = next_val
        save_config(config)
        panel_text, panel_markup = _build_start_panel(config)
        await query.edit_message_text(panel_text, parse_mode="Markdown", reply_markup=panel_markup)

    elif data == "btn_toggle_random_global":
        next_val = not _get_global_random_round_mode(config)
        config.setdefault("session_settings", {})["random_round_mode"] = next_val
        save_config(config)
        kb = [[InlineKeyboardButton("🔴 Global OFF Karein" if next_val else "🟢 Global ON Karein", callback_data="btn_toggle_random_global")]]
        msg = (
            "🎲 **Random 3-Digit Mode: ON**\nHar session ab `100–994` random number se start hoke lagatar 6 rounds `+1` post karega."
            if next_val
            else "🎯 **Random 3-Digit Mode: OFF**\nAb sessions `/setround` ke number se chalenge."
        )
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))

    elif data == "set_sticker_win":
        stk_id = _temp_sticker_cache.get(user_id)
        if stk_id:
            config["stickers"]["win_sticker_id"] = stk_id
            save_config(config)
            await query.edit_message_text("✅ Yeh sticker **WIN Sticker (80% Win Rate)** ke roop me save ho gaya! 💚")
        else:
            await query.edit_message_text("⚠️ Sticker cache expire ho gaya. Dubara sticker bhejein.")

    elif data == "set_sticker_loss":
        stk_id = _temp_sticker_cache.get(user_id)
        if stk_id:
            config["stickers"]["loss_sticker_id"] = stk_id
            save_config(config)
            await query.edit_message_text("✅ Yeh sticker **LOSS Sticker (20% Loss Rate)** ke roop me save ho gaya! ❤️")
        else:
            await query.edit_message_text("⚠️ Sticker cache expire ho gaya. Dubara sticker bhejein.")

    elif data == "set_post_pre":
        post_data = _temp_post_cache.get(user_id)
        if post_data:
            config["pre_post"] = post_data
            save_config(config)
            await query.edit_message_text("✅ Yeh post **Pre-Session Announcement (30 min pehle)** set ho gaya! 📢")
        else:
            await query.edit_message_text("⚠️ Post cache expire ho gaya. Dubara post bhejein.")

    elif data == "set_post_end":
        post_data = _temp_post_cache.get(user_id)
        if post_data:
            config["post_post"] = post_data
            save_config(config)
            await query.edit_message_text("✅ Yeh post **End-Session Announcement (Session ke baad)** set ho gaya! 🏁")
        else:
            await query.edit_message_text("⚠️ Post cache expire ho gaya. Dubara post bhejein.")

    elif data == "set_post_autopost":
        post_data = _temp_post_cache.get(user_id)
        if post_data:
            _autopost_draft[user_id] = {"mode": "create", "post_data": post_data}
            _admin_waiting_state[user_id] = "waiting_for_autopost_times"
            await query.edit_message_text(
                "⏰ Ab is Auto-Post ka **daily IST time** bhejein (e.g. `14:00 20:00`) ya `skip` likhein (manual only).",
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text("⚠️ Post cache expire ho gaya. Dubara post bhejein.")

    # --- AUTO-POST CALLBACKS ---
    elif data == "ap_list":
        await render_autopost_list(query, config, edit=True)

    elif data == "ap_add":
        _autopost_draft[user_id] = {"mode": "create"}
        _admin_waiting_state[user_id] = "waiting_for_autopost_media"
        await query.message.reply_text(
            "📩 **New Auto-Post:**\nText, Photo, Video, ya Sticker yahan bhejein/forward karein.\n*(Cancel: /cancel)*",
            parse_mode="Markdown"
        )

    elif data.startswith("ap_manage_"):
        ap_id = int(data.split("_")[2])
        await render_autopost_menu(query, ap_id, config)

    elif data.startswith("ap_send_"):
        ap_id = int(data.split("_")[2])
        ap = _find_autopost(config, ap_id)
        if not ap:
            await query.edit_message_text("❌ Auto-Post nahi mila.")
            return
        sent = await broadcast_autopost(context.bot, config, ap)
        links_txt = "\n".join(f"• {html.escape(s['link'])}" for s in sent) or "Koi active channel nahi mila."
        await query.message.reply_text(f"🚀 <b>Auto-Post #{ap_id} Sent:</b>\n\n{links_txt}", parse_mode="HTML")

    elif data.startswith("ap_toggle_"):
        ap_id = int(data.split("_")[2])
        ap = _find_autopost(config, ap_id)
        if ap:
            ap["is_active"] = not ap.get("is_active", True)
            save_config(config)
            _reschedule_jobs(context.job_queue, config)
            await render_autopost_menu(query, ap_id, config)

    elif data.startswith("ap_del_"):
        ap_id = int(data.split("_")[2])
        config["auto_posts"] = [a for a in config.get("auto_posts", []) if int(a.get("id", -1)) != ap_id]
        save_config(config)
        _reschedule_jobs(context.job_queue, config)
        await render_autopost_list(query, config, edit=True)

    elif data.startswith("ap_edit_content_"):
        ap_id = int(data.split("_")[3])
        _autopost_draft[user_id] = {"mode": "edit_content", "ap_id": ap_id}
        _admin_waiting_state[user_id] = "waiting_for_autopost_edit_content"
        await query.message.reply_text(f"✏️ Auto-Post `#{ap_id}` ke liye naya message/photo/video bhejein (/cancel).", parse_mode="Markdown")

    elif data.startswith("ap_edit_link_"):
        ap_id = int(data.split("_")[3])
        _autopost_draft[user_id] = {"mode": "edit_link", "ap_id": ap_id}
        _admin_waiting_state[user_id] = "waiting_for_autopost_edit_link"
        await query.message.reply_text(
            f"🔗 Auto-Post `#{ap_id}` ka link replace karne ke liye:\n"
            "Naya link bhejein (agar 1 link hai), ya `purana => naya` likhein. (/cancel)",
            parse_mode="Markdown"
        )

    elif data.startswith("ap_edit_time_"):
        ap_id = int(data.split("_")[3])
        _autopost_draft[user_id] = {"mode": "edit_time", "ap_id": ap_id}
        _admin_waiting_state[user_id] = "waiting_for_autopost_times"
        await query.message.reply_text(f"⏰ Auto-Post `#{ap_id}` ke liye naya IST time bhejein (e.g. `14:00 20:00` ya `skip`).", parse_mode="Markdown")

    # --- LIVE CHANNEL POST EDIT CALLBACKS ---
    elif data.startswith("ep_pick_url_"):
        idx = int(data.split("_")[3])
        sess = _editpost_sessions.get(user_id)
        if not sess or idx >= len(sess.get("unique_urls", [])):
            await query.message.reply_text("⚠️ Session expire ho gaya. Dubara `/editposts` run karein.", parse_mode="Markdown")
            return
        old_url = sess["unique_urls"][idx]
        sess["selected_old_url"] = old_url
        _admin_waiting_state[user_id] = "waiting_for_editpost_new_url"
        await query.message.reply_text(
            f"🔗 <b>Old Link:</b>\n<code>{html.escape(old_url)}</code>\n\nAb <b>naya link</b> bhejein (ye sabhi selected posts me replace ho jaayega):",
            parse_mode="HTML"
        )

    elif data == "ep_find_replace":
        if user_id not in _editpost_sessions:
            await query.message.reply_text("⚠️ Session expire ho gaya. Dubara `/editposts` run karein.", parse_mode="Markdown")
            return
        _admin_waiting_state[user_id] = "waiting_for_editpost_find_replace"
        await query.message.reply_text(
            "🔍 Replace karne ke liye format bhejein:\n`purana_link_ya_text => naya_link_ya_text`\n\n(/cancel to abort)",
            parse_mode="Markdown"
        )

    elif data == "ep_full_text":
        if user_id not in _editpost_sessions:
            await query.message.reply_text("⚠️ Session expire ho gaya. Dubara `/editposts` run karein.", parse_mode="Markdown")
            return
        _admin_waiting_state[user_id] = "waiting_for_editpost_full"
        await query.message.reply_text("📝 Sabhi selected posts par lagane ke liye poora naya text/caption bhejein (/cancel).", parse_mode="Markdown")

    elif data == "ep_step_by_step":
        sess = _editpost_sessions.get(user_id)
        if not sess:
            await query.message.reply_text("⚠️ Session expire ho gaya.")
            return
        sess["step_idx"] = 0
        await _show_step_prompt(query.message, user_id)

    elif data == "ep_add_more":
        if user_id not in _editpost_sessions:
            _admin_waiting_state[user_id] = "waiting_for_editpost_links"
        else:
            _admin_waiting_state[user_id] = "waiting_for_editpost_add_links"
        await query.message.reply_text("➕ Aur Telegram post links bhejein (ek ya multiple):", parse_mode="Markdown")

    elif data == "ep_sync_saved":
        sess = _editpost_sessions.get(user_id) or {}
        old_s, new_s = sess.get("last_old"), sess.get("last_new")
        if not old_s:
            await query.message.reply_text("⚠️ Koi recent replacement nahi mila.")
            return
        count = replace_in_saved_config_posts(config, old_s, new_s)
        save_config(config)
        await query.message.reply_text(f"✅ {count} saved bot post(s) (Pre-Post / Auto-Posts) me bhi link update kar diya gaya!", parse_mode="Markdown")

    elif data == "ep_cancel":
        _admin_waiting_state.pop(user_id, None)
        _editpost_sessions.pop(user_id, None)
        await query.edit_message_text("✅ Edit session close kar diya gaya.")

    # --- PER-CHANNEL ACTIONS ---
    elif data.startswith("manage_ch_"):
        ch_idx = int(data.split("_")[2])
        await render_channel_menu(query, ch_idx, config)

    elif data.startswith("ch_action_toggle_"):
        ch_idx = int(data.split("_")[3])
        channels = config.get("channels", [])
        if ch_idx < len(channels):
            channels[ch_idx]["is_active"] = not channels[ch_idx].get("is_active", True)
            save_config(config)
            await render_channel_menu(query, ch_idx, config)

    elif data.startswith("ch_action_random_"):
        ch_idx = int(data.split("_")[3])
        channels = config.get("channels", [])
        if ch_idx < len(channels):
            ch = channels[ch_idx]
            eff = get_effective_channel_settings(ch, config)
            ch["random_round_mode"] = not eff["random_round_mode"]
            save_config(config)
            await render_channel_menu(query, ch_idx, config)

    elif data.startswith("ch_action_run_"):
        ch_idx = int(data.split("_")[3])
        channels = config.get("channels", [])
        if ch_idx < len(channels):
            target_ch = channels[ch_idx]
            await query.message.reply_text(f"🚀 Channel `{target_ch.get('name')}` ({target_ch.get('channel_id')}) me session START ho gaya!", parse_mode="Markdown")
            context.application.create_task(run_channel_session(context.bot, target_ch, config))

    elif data.startswith("ch_action_round_"):
        ch_idx = int(data.split("_")[3])
        ch = config.get("channels", [])[ch_idx]
        await query.message.reply_text(
            f"🎯 **Round Number Badlna:**\n\n"
            f"Command likhein:\n`/setround {ch.get('channel_id')} <new_round>`\n\n"
            f"Example: `/setround {ch.get('channel_id')} 655`",
            parse_mode="Markdown"
        )

    elif data.startswith("ch_action_winrate_"):
        ch_idx = int(data.split("_")[3])
        ch = config.get("channels", [])[ch_idx]
        keyboard = [
            [
                InlineKeyboardButton("70%", callback_data=f"ch_set_wr_{ch_idx}_70"),
                InlineKeyboardButton("75%", callback_data=f"ch_set_wr_{ch_idx}_75"),
                InlineKeyboardButton("80%", callback_data=f"ch_set_wr_{ch_idx}_80"),
                InlineKeyboardButton("85%", callback_data=f"ch_set_wr_{ch_idx}_85"),
                InlineKeyboardButton("90%", callback_data=f"ch_set_wr_{ch_idx}_90")
            ],
            [
                InlineKeyboardButton("🔙 Back to Channel", callback_data=f"manage_ch_{ch_idx}")
            ]
        ]
        await query.edit_message_text(
            f"🎲 **Select Win Rate for:** `{ch.get('name')}`\n"
            f"Kripya niche diye options me se choose karein ya command se set karein:\n"
            f"`/setwinrate {ch.get('channel_id')} 85`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif data.startswith("ch_set_wr_"):
        parts = data.split("_")
        ch_idx = int(parts[3])
        pct = int(parts[4])
        channels = config.get("channels", [])
        if ch_idx < len(channels):
            channels[ch_idx]["win_rate"] = pct / 100.0
            save_config(config)
            await query.answer(f"Win Rate set to {pct}%!")
            await render_channel_menu(query, ch_idx, config)

    elif data.startswith("ch_action_game_"):
        ch_idx = int(data.split("_")[3])
        ch = config.get("channels", [])[ch_idx]
        await query.message.reply_text(
            f"🎮 **Game Title Badlna:**\n\n"
            f"Command likhein:\n`/setgametitle {ch.get('channel_id')} <title>`\n\n"
            f"Example:\n`/setgametitle {ch.get('channel_id')} WINGO 1 MIN`",
            parse_mode="Markdown"
        )

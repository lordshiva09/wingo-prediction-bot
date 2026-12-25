import sys
import os
import time
import asyncio
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import logging
import datetime
import zoneinfo
import telegram
from telegram.error import Conflict
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters
)
from config import load_config
from session_manager import (
    broadcast_pre_session,
    broadcast_session,
    broadcast_autopost,
    get_effective_channel_settings,
    run_channel_session,
    send_custom_post,
)
from admin_panel import (
    start_command,
    myid_command,
    help_command,
    status_command,
    set_times_command,
    set_winrate_command,
    set_gametitle_command,
    channels_command,
    add_channel_command,
    del_channel_command,
    set_round_command,
    random_round_command,
    pause_command,
    resume_command,
    preview_command,
    set_prepost_command,
    set_postpost_command,
    set_winsticker_command,
    set_losssticker_command,
    autopost_command,
    editpost_command,
    editposts_command,
    channel_post_tracker,
    cancel_command,
    start_session_command,
    send_prepost_command,
    send_postpost_command,
    admin_message_collector,
    button_callback_handler
)

# Configure logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger("WingoPredictionBot")

# Indian Standard Time (IST) Zone
IST = zoneinfo.ZoneInfo("Asia/Kolkata")


# --- DAILY SCHEDULER CALLBACKS ---

async def daily_prepost_callback(context):
    job_data = getattr(context.job, "data", None) or {}
    target_cid = job_data.get("channel_id")
    config = load_config()
    if not target_cid:
        logger.info("Executing scheduled PRE-SESSION post broadcast...")
        await broadcast_pre_session(context.bot, config)
        return
    ch = next((c for c in config.get("channels", []) if str(c.get("channel_id")).strip().lower() == str(target_cid).strip().lower()), None)
    if not ch or not ch.get("is_active", True):
        return
    eff = get_effective_channel_settings(ch, config)
    logger.info(f"Executing scheduled PRE-SESSION post for {ch['channel_id']}...")
    await send_custom_post(context.bot, ch["channel_id"], eff["pre_post"])


async def daily_session_callback(context):
    job_data = getattr(context.job, "data", None) or {}
    target_cid = job_data.get("channel_id")
    config = load_config()
    if not target_cid:
        logger.info("Executing scheduled 6-ROUND PREDICTION SESSION broadcast...")
        await broadcast_session(context.bot, config)
        return
    ch = next((c for c in config.get("channels", []) if str(c.get("channel_id")).strip().lower() == str(target_cid).strip().lower()), None)
    if not ch or not ch.get("is_active", True):
        return
    logger.info(f"Executing scheduled PREDICTION SESSION for {ch['channel_id']}...")
    await run_channel_session(context.bot, ch, config)


async def daily_autopost_callback(context):
    job_data = getattr(context.job, "data", None) or {}
    ap_id = job_data.get("autopost_id")
    if ap_id is None:
        return
    config = load_config()
    ap_item = next((a for a in config.get("auto_posts", []) if a.get("id") == ap_id), None)
    if not ap_item or not ap_item.get("is_active", True):
        return
    logger.info(f"Executing scheduled AUTO-POST #{ap_id} ({ap_item.get('name', 'Post')})...")
    await broadcast_autopost(context.bot, config, ap_item)


def schedule_all_daily_jobs(job_queue, config: dict):
    """Schedules per-channel pre-posts, sessions, and custom auto-posts for all configured IST times."""
    if not job_queue:
        return

    # Remove existing daily and autopost jobs
    existing = [
        j for j in job_queue.jobs()
        if j.name and (j.name.startswith("daily_") or j.name.startswith("autopost_"))
    ]
    for j in existing:
        j.schedule_removal()

    for idx, ch in enumerate(config.get("channels", [])):
        cid = ch.get("channel_id")
        if not cid:
            continue
        eff = get_effective_channel_settings(ch, config)
        times_list = eff.get("session_times", [])
        offset_mins = int(eff.get("pre_post_minutes_before", 30))

        for t_str in times_list:
            try:
                parts = str(t_str).strip().split(":")
                h, m = int(parts[0]), int(parts[1])
                sess_time = datetime.time(hour=h, minute=m, tzinfo=IST)

                ref_dt = datetime.datetime(2000, 1, 1, h, m) - datetime.timedelta(minutes=offset_mins)
                pre_time = datetime.time(hour=ref_dt.hour, minute=ref_dt.minute, tzinfo=IST)

                job_queue.run_daily(
                    daily_prepost_callback,
                    time=pre_time,
                    data={"channel_id": cid},
                    name=f"daily_prepost_ch{idx}_{h:02d}_{m:02d}"
                )
                job_queue.run_daily(
                    daily_session_callback,
                    time=sess_time,
                    data={"channel_id": cid},
                    name=f"daily_session_ch{idx}_{h:02d}_{m:02d}"
                )
                logger.info(
                    f"[{cid}] Scheduled Daily Session at {sess_time.strftime('%I:%M %p')} IST "
                    f"(Pre-post at {pre_time.strftime('%I:%M %p')} IST)"
                )
            except Exception as e:
                logger.error(f"[{cid}] Error scheduling time {t_str}: {e}")

    # Schedule configured Auto-Posts
    for ap in config.get("auto_posts", []):
        if not ap.get("is_active", True):
            continue
        ap_id = ap.get("id")
        for t_str in ap.get("times", []):
            try:
                parts = t_str.strip().split(":")
                h, m = int(parts[0]), int(parts[1])
                ap_time = datetime.time(hour=h, minute=m, tzinfo=IST)
                job_queue.run_daily(
                    daily_autopost_callback,
                    time=ap_time,
                    data={"autopost_id": ap_id},
                    name=f"autopost_{ap_id}_{h:02d}_{m:02d}"
                )
                logger.info(f"Scheduled Auto-Post #{ap_id} at {ap_time.strftime('%I:%M %p')} IST")
            except Exception as e:
                logger.error(f"Error scheduling autopost #{ap_id} time {t_str}: {e}")


async def post_init(application):
    """Initializes daily jobs on bot launch."""
    config = load_config()
    schedule_all_daily_jobs(application.job_queue, config)


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"WINGO 30 SEC Prediction Bot is Running 24/7!")

    def do_HEAD(self):
        # UptimeRobot and cloud probes often send HEAD requests; without this, BaseHTTPRequestHandler returns 501.
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    """Starts a non-blocking HTTP server for cloud platforms (Render, Railway, Koyeb)."""
    port = int(os.environ.get("PORT", 8080))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        logger.info(f"Cloud Health Check Server listening on port {port}")
    except Exception as e:
        logger.warning(f"Could not bind health check server on port {port}: {e}")


def build_application(token: str):
    """Builds and configures a fresh Telegram Application instance."""
    app = (
        ApplicationBuilder()
        .token(token)
        .connect_timeout(15.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .post_init(post_init)
        .build()
    )

    # Admin Control Commands
    app.add_handler(CommandHandler(["start", "admin"], start_command))
    app.add_handler(CommandHandler(["status", "nextsession"], status_command))
    app.add_handler(CommandHandler(["settimes", "setschedule"], set_times_command))
    app.add_handler(CommandHandler("myid", myid_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("preview", preview_command))

    # Custom Posts & Stickers Setup
    app.add_handler(CommandHandler("setprepost", set_prepost_command))
    app.add_handler(CommandHandler("setpostpost", set_postpost_command))
    app.add_handler(CommandHandler("setwinsticker", set_winsticker_command))
    app.add_handler(CommandHandler("setlosssticker", set_losssticker_command))
    app.add_handler(CommandHandler(["autopost", "autoposts"], autopost_command))
    app.add_handler(CommandHandler(["editpost", "editlink", "replacelink"], editpost_command))
    app.add_handler(CommandHandler(["editposts", "editmultiposts", "bulkedit"], editposts_command))
    app.add_handler(CommandHandler("cancel", cancel_command))

    # Session Execution & Testing
    app.add_handler(CommandHandler("startsession", start_session_command))
    app.add_handler(CommandHandler("sendprepost", send_prepost_command))
    app.add_handler(CommandHandler("sendpostpost", send_postpost_command))

    # Channel Management
    app.add_handler(CommandHandler("channels", channels_command))
    app.add_handler(CommandHandler("addchannel", add_channel_command))
    app.add_handler(CommandHandler("delchannel", del_channel_command))
    app.add_handler(CommandHandler("setround", set_round_command))
    app.add_handler(CommandHandler(["randomround", "randomrounds"], random_round_command))
    app.add_handler(CommandHandler("setwinrate", set_winrate_command))
    app.add_handler(CommandHandler("setgametitle", set_gametitle_command))
    app.add_handler(CommandHandler("pause", pause_command))
    app.add_handler(CommandHandler("resume", resume_command))

    # Button Callbacks
    app.add_handler(CallbackQueryHandler(button_callback_handler))

    # Track channel posts automatically for private/future bulk link replacement
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST | filters.UpdateType.EDITED_CHANNEL_POST, channel_post_tracker))

    # Message Collector for saving custom text, photo, stickers (private admin chats only)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, admin_message_collector))

    # Global Error Handler (Gracefully handles 409 Conflict during cloud rolling deploys)
    async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        if isinstance(err, Conflict):
            logger.warning("Telegram 409 Conflict caught: waiting 8s for old cloud container to release connection...")
            await asyncio.sleep(8)
            return
        logger.error("Unhandled bot exception:", exc_info=err)

    app.add_error_handler(global_error_handler)
    return app


def main():
    start_health_server()
    config = load_config()
    token = config.get("bot_token", "").strip()

    if not token or token == "YOUR_BOT_TOKEN_HERE":
        print("\n" + "="*65)
        print("⚠️ ERROR: Telegram Bot Token set nahi hai!")
        print("Kripya 'config.json' file me apna bot token dalein:")
        print("Example: \"bot_token\": \"7123456789:AAHxyz...\"")
        print("="*65 + "\n")
        sys.exit(1)

    print("🚀 Initializing WINGO 30 SEC Prediction Master Bot...")
    print("✅ Bot is online and listening for commands! Press Ctrl+C to stop.")
    while True:
        # Rebuild Application and event loop per attempt because run_polling closes the loop on exit.
        asyncio.set_event_loop(asyncio.new_event_loop())
        app = build_application(token)
        try:
            app.run_polling(drop_pending_updates=True, bootstrap_retries=10)
            break
        except Conflict:
            logger.warning("409 Conflict during polling bootstrap. Sleeping 8s before retrying...")
            time.sleep(8)
        except Exception as e:
            logger.error(f"Polling error: {e}. Retrying in 5 seconds...")
            time.sleep(5)


if __name__ == "__main__":
    main()

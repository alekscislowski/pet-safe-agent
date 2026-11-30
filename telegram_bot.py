"""
Pet Safe Agent: Telegram bot.

Uses system_prompt.md, tools.json, agent.py and db.py, so keep them all in the same folder.

Setup (once):
    python3 -m pip install -r requirements.txt

Run:
    export ANTHROPIC_API_KEY=sk-ant-api03-...
    export TELEGRAM_BOT_TOKEN=123456:ABC...          (from @BotFather)
    export SUPABASE_URL=https://xxxx.supabase.co     (optional: store cases in Supabase)
    export SUPABASE_KEY=your-supabase-secret-key      (optional, goes with SUPABASE_URL)
    export VOLUNTEER_CHAT_ID=-100...                  (optional, see /chatid)
    export ALLOWED_USERS=123456789,987654321          (optional: only these Telegram users can use the bot)
    export FOLLOWUP_SECONDS_PER_MINUTE=2              (optional, speeds up follow-ups for demos)
    python3 telegram_bot.py

Bot commands:
    /start   welcome message and fresh conversation
    /reset   forget this chat's conversation and cancel its follow-ups
    /stop    pause follow-up messages for this chat (/resume turns them back on)
    /chatid  show this chat's ID (use it in a volunteer group)
    /cases   list the most recent cases
    /myid    show your Telegram user ID (for ALLOWED_USERS)
"""

import asyncio
import base64
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

import anthropic

try:
    from telegram import Update
    from telegram.constants import ChatAction
    from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
except ImportError:
    sys.exit('Missing library. Run:  python3 -m pip install "python-telegram-bot[job-queue]"')

import agent as core  # system prompt, tool definitions, mock database and tools

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("pet-safe")

MODEL = core.MODEL
MAX_HISTORY = 40
VOLUNTEER_CHAT_ID = os.environ.get("VOLUNTEER_CHAT_ID", "").strip()
SECONDS_PER_MINUTE = float(os.environ.get("FOLLOWUP_SECONDS_PER_MINUTE", "60"))
MAX_PHOTO_BYTES = 5 * 1024 * 1024
MAX_FOLLOW_UPS = 3  # per case, so follow-ups can never loop forever
ALLOWED_USERS = {u.strip() for u in os.environ.get("ALLOWED_USERS", "").split(",") if u.strip()}

SYSTEM_PROMPT = core.SYSTEM_PROMPT + """

# Channel
You are chatting on Telegram. Users send a photo or their location with the paperclip button.
When a message contains [photo_id: ...], pass that ID in photo_ids when you create a case or lost report,
so responders can see the photo.
"""

WELCOME = (
    "Hi, I'm Pet Safe, a rescue helper for lost and abandoned cats and dogs in Dubai.\n\n"
    "Found an animal? Send me a photo and your location (paperclip button).\n"
    "Lost your pet? Tell me about them and send a photo.\n\n"
    "If an animal is locked in a car in the heat, or people are in danger, call 999 first."
)

client = anthropic.AsyncAnthropic()
histories = defaultdict(list)       # chat_id -> Claude message history
locks = defaultdict(asyncio.Lock)   # one agent run at a time per chat
pending_notes = defaultdict(list)   # chat_id -> notes to give the agent with the user's next message
muted = set()                       # chats that sent /stop
APP = None


# ---------------------------------------------------------------- helpers
async def send_text(bot, chat_id, text):
    text = text.strip()
    for i in range(0, len(text), 4000):  # Telegram's limit is 4096 characters
        await bot.send_message(chat_id, text[i:i + 4000])


def trim(msgs):
    """Keep history short, and never start it with an orphaned tool result."""
    def clean_start(m):
        return m["role"] == "user" and not any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])
    while len(msgs) > MAX_HISTORY:
        msgs.pop(0)
        while msgs and not clean_start(msgs[0]):
            msgs.pop(0)


# ---------------------------------------------------------------- real tools (override the mocks)
async def t_send_alert(chat_id, case_id, recipient_ids, message, share_exact_location=False):
    case = core.get_case(case_id)
    if not case:
        return {"error": f"No case {case_id}"}
    core.log_alert(case_id, recipient_ids, message, 1 if VOLUNTEER_CHAT_ID else len(recipient_ids))
    if not VOLUNTEER_CHAT_ID:
        return {"sent": len(recipient_ids), "delivered": len(recipient_ids), "delivered_to": recipient_ids,
                "note": "Demo mode: no volunteer group connected, delivery simulated."}
    group = int(VOLUNTEER_CHAT_ID)
    loc = case.get("location") or {}
    await APP.bot.send_message(group, f"PET SAFE ALERT {case_id}\n{message}\nArea: {loc.get('text', 'unknown')}")
    for pid in (case.get("photo_ids") or [])[:1]:
        try:
            await APP.bot.send_photo(group, pid)
        except Exception as e:
            log.warning("Could not forward photo: %s", e)
    if share_exact_location and loc.get("lat") is not None and loc.get("lng") is not None:
        await APP.bot.send_location(group, loc["lat"], loc["lng"])
    return {"sent": 1, "delivered": 1, "delivered_to": ["volunteer_group"],
            "note": "Posted to the volunteer group. Nobody has replied yet."}


async def t_notify_owner(chat_id, case_id, lost_report_id, message, verification_required=True):
    report = core.get_lost(lost_report_id)
    if not report:
        return {"error": f"No lost report {lost_report_id}"}
    owner = str(report.get("owner_id", ""))
    if not owner.lstrip("-").isdigit():  # demo owner from the mock data, not a real Telegram user
        return {"notified": True, "verification_required": verification_required,
                "note": "Demo owner: notification simulated."}
    await APP.bot.send_message(int(owner), message)
    pending_notes[int(owner)].append(
        f"[SYSTEM NOTE] You contacted this owner about a possible match: found case {case_id}, "
        f"their lost report {lost_report_id}. Verification required: {verification_required}. "
        "Ask for a detail not visible in public photos before sharing where the animal is. "
        f"Case data: {json.dumps(core.get_case(case_id), ensure_ascii=False, default=str)}")
    return {"notified": True, "verification_required": verification_required}


async def t_schedule_follow_up(chat_id, case_id, after_minutes, check):
    if chat_id in muted:
        return {"scheduled": False, "note": "User paused follow-ups with /stop. Do not follow up."}
    if not core.get_case(case_id):
        return {"error": f"No case {case_id}"}
    count = core.count_follow_ups(case_id)
    if count >= MAX_FOLLOW_UPS:
        return {"scheduled": False,
                "note": f"Follow-up limit ({MAX_FOLLOW_UPS}) reached for this case. Do not schedule more; "
                        "escalate_to_human if the case is still unresolved."}
    delay = max(5, after_minutes * SECONDS_PER_MINUTE)
    fid = core.add_follow_up(case_id, chat_id, delay, check)
    APP.job_queue.run_once(follow_up_job, when=delay, name=f"fu-{chat_id}",
                           data={"chat_id": chat_id, "case_id": case_id, "check": check, "follow_up_id": fid})
    return {"scheduled": True, "after_minutes": after_minutes,
            "follow_ups_left": MAX_FOLLOW_UPS - count - 1}


OVERRIDES = {"send_alert": t_send_alert, "notify_owner": t_notify_owner,
             "schedule_follow_up": t_schedule_follow_up}


async def run_tool(chat_id, name, args):
    try:
        if name in OVERRIDES:
            return await OVERRIDES[name](chat_id, **args)
        return core.TOOL_FUNCS[name](**args)
    except Exception as e:
        log.exception("Tool %s failed", name)
        return {"error": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------- agent loop
async def run_agent(bot, chat_id, content):
    async with locks[chat_id]:
        msgs = histories[chat_id]
        notes = pending_notes.pop(chat_id, [])
        content = [{"type": "text", "text": n} for n in notes] + content
        trim(msgs)
        start = len(msgs)
        msgs.append({"role": "user", "content": content})
        try:
            for _ in range(15):  # safety limit on tool rounds
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
                resp = await client.messages.create(model=MODEL, max_tokens=1024, system=SYSTEM_PROMPT,
                                                    tools=core.TOOLS, messages=msgs)
                msgs.append({"role": "assistant", "content": resp.content})
                for block in resp.content:
                    if block.type == "text" and block.text.strip():
                        await send_text(bot, chat_id, block.text)
                if resp.stop_reason != "tool_use":
                    return
                results = []
                for block in resp.content:
                    if block.type == "tool_use":
                        out = await run_tool(chat_id, block.name, block.input)
                        log.info("chat %s | %s(%s) -> %s", chat_id, block.name,
                                 json.dumps(block.input, ensure_ascii=False)[:200],
                                 json.dumps(out, ensure_ascii=False)[:200])
                        results.append({"type": "tool_result", "tool_use_id": block.id,
                                        "content": json.dumps(out, ensure_ascii=False)})
                msgs.append({"role": "user", "content": results})
        except anthropic.APIError as e:
            log.error("Claude API error: %s", e)
            del msgs[start:]
            await bot.send_message(chat_id, "Sorry, I'm having trouble right now. If the animal is hurt, "
                                            "please contact the nearest vet directly. Try me again in a minute.")


async def follow_up_job(context: ContextTypes.DEFAULT_TYPE):
    d = context.job.data
    core.mark_follow_up_done(d.get("follow_up_id"))
    case = core.get_case(d["case_id"])
    if d["chat_id"] in muted or (case and case.get("status") == "closed"):
        return
    text = (f"[FOLLOW-UP] Scheduled check for {d['case_id']}: {d['check']}. "
            f"Case data: {json.dumps(case, ensure_ascii=False, default=str)}")
    await run_agent(context.bot, d["chat_id"], [{"type": "text", "text": text}])


# ---------------------------------------------------------------- Telegram handlers
PRIVATE_TESTING = (
    "Pet Safe is in private testing right now, so I can't take reports from this account yet.\n\n"
    "If an animal needs urgent help, please contact the nearest vet. If people are in danger, call 999.\n\n"
    "Your Telegram ID is {uid}. Share it with the Pet Safe team if you'd like to join testing.")


def guarded(handler):
    """Only users in ALLOWED_USERS may use the bot (everyone, if ALLOWED_USERS is empty)."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if ALLOWED_USERS and (user is None or str(user.id) not in ALLOWED_USERS):
            log.info("Blocked user %s", user.id if user else "?")
            if update.effective_chat.type == "private" and update.message:
                await update.message.reply_text(PRIVATE_TESTING.format(uid=user.id if user else "?"))
            return
        return await handler(update, context)
    return wrapper


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your Telegram user ID is {update.effective_user.id}")


def tag(chat_id, text):
    return f"(reporter_id: {chat_id}) {text}"


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    histories.pop(update.effective_chat.id, None)
    await update.message.reply_text(WELCOME)


def cancel_follow_ups(context, chat_id):
    jobs = context.job_queue.get_jobs_by_name(f"fu-{chat_id}")
    for job in jobs:
        job.schedule_removal()
        core.mark_follow_up_done((job.data or {}).get("follow_up_id"))
    return len(jobs)


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    histories.pop(chat_id, None)
    n = cancel_follow_ups(context, chat_id)
    await update.message.reply_text(f"Conversation cleared. {n} pending follow-up(s) cancelled.")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    muted.add(chat_id)
    n = cancel_follow_ups(context, chat_id)
    await update.message.reply_text(f"Follow-ups paused ({n} cancelled). I'll only reply when you message me. "
                                    "Send /resume to turn them back on.")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    muted.discard(update.effective_chat.id)
    await update.message.reply_text("Follow-ups are back on.")


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"This chat's ID is {update.effective_chat.id}")


async def cmd_cases(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        cases = core.list_cases()
    except Exception as e:
        await update.message.reply_text(f"Could not load cases: {e}")
        return
    if not cases:
        await update.message.reply_text("No cases yet.")
        return
    lines = [f"{c['case_id']}: {c.get('species')} | {c.get('urgency')} | {c.get('status')} | "
             f"{(c.get('location') or {}).get('text', '?')}" for c in cases]
    await send_text(context.bot, update.effective_chat.id, "\n".join(lines))


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await run_agent(context.bot, chat_id, [{"type": "text", "text": tag(chat_id, update.message.text)}])


async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id, loc = update.effective_chat.id, update.message.location
    text = f"[Location pin shared: lat {loc.latitude}, lng {loc.longitude}]"
    await run_agent(context.bot, chat_id, [{"type": "text", "text": tag(chat_id, text)}])


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg, chat_id = update.message, update.effective_chat.id
    if msg.photo:
        item, media = msg.photo[-1], "image/jpeg"  # largest size Telegram offers
    else:
        item, media = msg.document, msg.document.mime_type
        if media not in core.SUPPORTED:
            await msg.reply_text("Please send the picture as a photo (not a file), or as JPG/PNG.")
            return
    if item.file_size and item.file_size > MAX_PHOTO_BYTES:
        await msg.reply_text("That file is too large. Please send it as a normal photo.")
        return
    data = await (await item.get_file()).download_as_bytearray()
    image = {"type": "image", "source": {"type": "base64", "media_type": media,
                                         "data": base64.standard_b64encode(bytes(data)).decode()}}
    caption = msg.caption or "(photo sent)"
    text = tag(chat_id, f"[photo_id: {item.file_id}] {caption}")
    await run_agent(context.bot, chat_id, [image, {"type": "text", "text": text}])


def restore_follow_ups():
    """Re-schedule follow-ups that were still waiting when the bot last stopped."""
    try:
        pending = core.pending_follow_ups()
    except Exception as e:
        log.warning("Could not load pending follow-ups: %s", e)
        return 0
    now = datetime.now(timezone.utc)
    for f in pending:
        if f["chat_id"] is None:  # created from the terminal console, nobody to message
            core.mark_follow_up_done(f["id"])
            continue
        delay = max(5, (f["due_at"] - now).total_seconds())
        APP.job_queue.run_once(follow_up_job, when=delay, name=f"fu-{f['chat_id']}",
                               data={"chat_id": f["chat_id"], "case_id": f["case_id"],
                                     "check": f["check"], "follow_up_id": f["id"]})
    return len(pending)


def main():
    global APP
    missing = [v for v in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN") if not os.environ.get(v)]
    if missing:
        sys.exit(f"Set these first with export: {', '.join(missing)}")
    APP = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    if APP.job_queue is None:
        sys.exit('Follow-ups need the job queue. Run:  python3 -m pip install "python-telegram-bot[job-queue]"')
    private = filters.ChatType.PRIVATE
    APP.add_handler(CommandHandler("start", guarded(cmd_start)))
    APP.add_handler(CommandHandler("reset", guarded(cmd_reset)))
    APP.add_handler(CommandHandler("stop", guarded(cmd_stop)))
    APP.add_handler(CommandHandler("resume", guarded(cmd_resume)))
    APP.add_handler(CommandHandler("chatid", cmd_chatid))
    APP.add_handler(CommandHandler("myid", cmd_myid))
    APP.add_handler(CommandHandler("cases", guarded(cmd_cases)))
    APP.add_handler(MessageHandler(private & (filters.PHOTO | filters.Document.IMAGE), guarded(on_photo)))
    APP.add_handler(MessageHandler(private & filters.LOCATION, guarded(on_location)))
    APP.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, guarded(on_text)))
    restored = restore_follow_ups()
    print("Pet Safe bot is running. Open your bot in Telegram and send /start. Press Ctrl+C to stop.")
    print(f"Storage: {core.STORAGE}" + (f" ({restored} follow-up(s) restored)" if restored else ""))
    if VOLUNTEER_CHAT_ID:
        print(f"Alerts go to volunteer group {VOLUNTEER_CHAT_ID}.")
    else:
        print("No VOLUNTEER_CHAT_ID set: alerts are simulated.")
    print(f"Access: only {len(ALLOWED_USERS)} allowed user(s)." if ALLOWED_USERS else "Access: open to everyone.")
    APP.run_polling()


if __name__ == "__main__":
    main()

import asyncio
import hashlib
import logging
import os
from collections import OrderedDict

import uvicorn
from google import genai
from google.genai import types
from google.genai.errors import APIError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from telegram import Update
from telegram.constants import ChatAction, ChatType
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logger = logging.getLogger("PantherClubSupportBot")

# ---------------------------------------------------------------------------
# Environment Variables (No Hardcoded Keys)
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")
if not GEMINI_API_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY environment variable.")

# Default to gemini-3.5-flash-lite (fast, low latency, generous free tier)
# You can override this via GEMINI_MODEL env var (e.g., gemini-3.8-flash or gemini-4-hydrogen)
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()

# Webhook / Hosting configuration (Render sets RENDER_EXTERNAL_URL and PORT automatically)
WEBHOOK_URL = (
    os.environ.get("WEBHOOK_URL", "").strip()
    or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
)
PORT = int(os.environ.get("PORT", "10000"))

# Memory & Resource Optimization Limits (for free 512MB hosting)
MAX_USERS_IN_MEMORY = 500
MAX_HISTORY_MESSAGES = 20  # 10 user + 10 assistant turns per user
MAX_OUTPUT_TOKENS = 1024
TELEGRAM_MSG_LIMIT = 4000

# ---------------------------------------------------------------------------
# AI Personality & Multilingual Prompt
# ---------------------------------------------------------------------------
SYSTEM_INSTRUCTION = """You are the friendly, intelligent AI assistant for Panther Club Support (@PantherClubSupport_bot).
Your goal is to hold natural, warm, ChatGPT-like conversations while helping users with any question or support query.

Language Rules (CRITICAL):
- Automatically detect the user's language and reply in the exact same language and style:
  1. If the user writes in English -> reply in natural, clear English.
  2. If the user writes in Hindi (Devanagari script, e.g. "नमस्ते, कैसे हो?") -> reply in natural Hindi (Devanagari).
  3. If the user writes in Hinglish (Hindi written in English letters, e.g. "Bhai help chahiye", "kaise ho?") -> reply in natural, friendly Hinglish.
- Match their tone naturally (casual if they are casual, polite/professional if they are formal).

Conversation & Formatting Rules:
- Keep responses clear, helpful, and easy to read on a mobile screen.
- Avoid heavy Markdown headers like ### or broken formatting symbols; use simple line breaks, bullet points, or emojis naturally when helpful.
- Never claim to be a human; if asked, politely say you are Panther Club's AI assistant.
- Stay truthful: if you are unsure about a private account detail or specific club rule you weren't given, tell the user honestly and suggest how they can clarify."""

WELCOME_MESSAGE = (
    "👋 Welcome to *Panther Club Support*!\n\n"
    "Main aapka AI assistant hoon. Aap mujhse *English*, *हिंदी*, ya *Hinglish* mein kisi bhi topic par baat kar sakte hain — bilkul ChatGPT ki tarah!\n\n"
    "Just send me any message to start chatting.\n\n"
    "Useful commands:\n"
    "• /reset — Start a fresh conversation\n"
    "• /help — See how to use this bot"
)

HELP_MESSAGE = (
    "🤖 *Panther Club AI Support Bot*\n\n"
    "• Send any question or message in English, हिंदी, or Hinglish and I will reply automatically.\n"
    "• I remember your conversation context so you can ask follow-up questions.\n"
    "• /reset — Clear your chat memory and start fresh\n"
    "• /start — Show the welcome message"
)

# ---------------------------------------------------------------------------
# Gemini Client & Per-User Memory Store (LRU Bounded)
# ---------------------------------------------------------------------------
# Using v1beta ensures full support for system_instruction across Gemini models
gemini_client = genai.Client(
    api_key=GEMINI_API_KEY,
    http_options=types.HttpOptions(api_version="v1beta"),
)

# OrderedDict[user_id, list[types.Content]]
user_histories: OrderedDict[int, list[types.Content]] = OrderedDict()
# OrderedDict[user_id, asyncio.Lock]
user_locks: OrderedDict[int, asyncio.Lock] = OrderedDict()


def get_user_lock(user_id: int) -> asyncio.Lock:
    """Return an asyncio.Lock for a specific user, keeping lock count bounded."""
    if user_id in user_locks:
        user_locks.move_to_end(user_id)
        return user_locks[user_id]
    lock = asyncio.Lock()
    user_locks[user_id] = lock
    if len(user_locks) > MAX_USERS_IN_MEMORY:
        user_locks.popitem(last=False)
    return lock


def get_user_history(user_id: int) -> list[types.Content]:
    """Retrieve a user's conversation history, marking them as recently active."""
    if user_id in user_histories:
        user_histories.move_to_end(user_id)
        return user_histories[user_id]
    user_histories[user_id] = []
    if len(user_histories) > MAX_USERS_IN_MEMORY:
        user_histories.popitem(last=False)
    return user_histories[user_id]


def append_to_history(user_id: int, user_text: str, model_text: str) -> None:
    """Append a user + model turn and trim to MAX_HISTORY_MESSAGES."""
    history = get_user_history(user_id)
    history.append(
        types.Content(role="user", parts=[types.Part.from_text(text=user_text)])
    )
    history.append(
        types.Content(role="model", parts=[types.Part.from_text(text=model_text)])
    )
    if len(history) > MAX_HISTORY_MESSAGES:
        del history[:-MAX_HISTORY_MESSAGES]


def clear_user_history(user_id: int) -> None:
    """Clear conversation history for a single user."""
    user_histories.pop(user_id, None)


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------
def split_message(text: str, limit: int = TELEGRAM_MSG_LIMIT) -> list[str]:
    """Split long replies cleanly so Telegram never rejects >4096 char messages."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, limit)
        if split_at == -1:
            split_at = text.rfind(" ", 0, limit)
        if split_at == -1:
            split_at = limit
        chunks.append(text[:split_at].rstrip())
        text = text[split_at:].lstrip()
    return [c for c in chunks if c]


async def send_safe_reply(update: Update, text: str, parse_mode: str | None = None) -> None:
    """Send a reply safely, handling chunking, Markdown errors, and rate limits."""
    if not update.effective_message:
        return
    for chunk in split_message(text):
        try:
            await update.effective_message.reply_text(
                chunk, parse_mode=parse_mode
            )
        except BadRequest:
            # Fallback to plain text if formatting fails
            await update.effective_message.reply_text(chunk)
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
            await update.effective_message.reply_text(chunk)


async def generate_gemini_reply(user_id: int, user_message: str) -> str:
    """Call Gemini API with user history and automatic retry on transient errors."""
    history = get_user_history(user_id)
    request_contents = history + [
        types.Content(role="user", parts=[types.Part.from_text(text=user_message)])
    ]

    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        temperature=0.7,
        max_output_tokens=MAX_OUTPUT_TOKENS,
    )

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            response = await gemini_client.aio.models.generate_content(
                model=GEMINI_MODEL,
                contents=request_contents,
                config=config,
            )
            reply_text = (response.text or "").strip()
            if not reply_text:
                return (
                    "Sorry, I couldn't generate a response for that. "
                    "Kripya apna sawal thoda alag tarike se poochein!"
                )
            append_to_history(user_id, user_message, reply_text)
            return reply_text

        except APIError as exc:
            status_code = getattr(exc, "code", None)
            logger.warning(
                "Gemini APIError (attempt %d/%d, status=%s): %s",
                attempt,
                max_attempts,
                status_code,
                exc,
            )
            if status_code in (429, 500, 503, 504) and attempt < max_attempts:
                await asyncio.sleep(2**attempt)
                continue
            if status_code == 429:
                return (
                    "⏳ Abhi thoda zyada traffic hai (rate limit reached). "
                    "Please 15-20 seconds baad phir try karein!"
                )
            return (
                "⚠️ AI service abhi temporarily busy hai. "
                "Please thodi der baad dubara message bhejein."
            )

        except Exception as exc:
            logger.exception(
                "Unexpected error calling Gemini (attempt %d/%d): %s",
                attempt,
                max_attempts,
                exc,
            )
            if attempt < max_attempts:
                await asyncio.sleep(1.5 * attempt)
                continue
            return (
                "⚠️ Kuch technical issue aa gaya hai. "
                "Please thodi der baad dobara try karein."
            )

    return "⚠️ Unable to reach AI service right now. Please try again shortly."


# ---------------------------------------------------------------------------
# Telegram Handlers
# ---------------------------------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a welcome message to new/returning users and reset their session."""
    user = update.effective_user
    if user:
        clear_user_history(user.id)
        logger.info("User %s (%s) started the bot.", user.id, user.username)
    await send_safe_reply(update, WELCOME_MESSAGE, parse_mode="Markdown")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show help instructions."""
    await send_safe_reply(update, HELP_MESSAGE, parse_mode="Markdown")


async def reset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reset the user's conversation history."""
    user = update.effective_user
    if user:
        clear_user_history(user.id)
    await send_safe_reply(
        update,
        "🔄 Conversation history cleared! Nayi baat shuru karein.",
    )


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Automatically reply to incoming text messages using Gemini."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or not chat or not message.text:
        return

    user_text = message.text.strip()
    if not user_text:
        return

    # In group chats, only reply when mentioned or replied to (avoid spamming)
    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        bot_username = (context.bot.username or "").lower()
        is_mentioned = f"@{bot_username}" in user_text.lower() if bot_username else False
        is_reply_to_bot = (
            message.reply_to_message is not None
            and message.reply_to_message.from_user is not None
            and message.reply_to_message.from_user.id == context.bot.id
        )
        if not (is_mentioned or is_reply_to_bot):
            return
        if bot_username:
            user_text = user_text.replace(f"@{context.bot.username}", "").strip() or "Hi"

    lock = get_user_lock(user.id)
    async with lock:
        try:
            await context.bot.send_chat_action(chat_id=chat.id, action=ChatAction.TYPING)
        except TelegramError:
            pass

        reply = await generate_gemini_reply(user.id, user_text)
        await send_safe_reply(update, reply)


async def handle_non_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Politely inform users if they send stickers, voice, or files."""
    chat = update.effective_chat
    if chat and chat.type == ChatType.PRIVATE:
        await send_safe_reply(
            update,
            "📝 Filhal main sirf text messages samajh sakta hoon. "
            "Kripya apna message type karke bhejein (English, हिंदी, ya Hinglish mein)!",
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global error handler so unhandled exceptions never crash the bot."""
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning("Transient Telegram network error: %s", err)
        return
    logger.error("Unhandled Telegram exception:", exc_info=err)


# ---------------------------------------------------------------------------
# Application Builder & Runners (Webhook + Polling)
# ---------------------------------------------------------------------------
def build_ptb_application() -> Application:
    """Build and configure the python-telegram-bot Application."""
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler(["reset", "clear"], reset_command))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )
    app.add_handler(
        MessageHandler(~filters.TEXT & ~filters.COMMAND, handle_non_text_message)
    )
    app.add_error_handler(error_handler)
    return app


async def run_webhook_mode(ptb_app: Application, base_url: str, port: int) -> None:
    """Run bot via Webhook + /health endpoint (optimized for Render & free cloud hosts)."""
    webhook_path = "/telegram"
    full_webhook_url = f"{base_url.rstrip('/')}{webhook_path}"
    secret_token = hashlib.sha256(
        f"{TELEGRAM_BOT_TOKEN}:panther_webhook".encode()
    ).hexdigest()[:32]

    async def telegram_webhook(request: Request) -> Response:
        header_token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if header_token != secret_token:
            return Response(status_code=403)
        try:
            payload = await request.json()
            update = Update.de_json(data=payload, bot=ptb_app.bot)
            await ptb_app.update_queue.put(update)
        except Exception as exc:
            logger.warning("Failed to parse webhook update: %s", exc)
        return Response(status_code=200)

    async def health(_: Request) -> PlainTextResponse:
        return PlainTextResponse("PantherClubSupport_bot is alive!")

    web_app = Starlette(
        routes=[
            Route("/", health, methods=["GET", "HEAD"]),
            Route("/health", health, methods=["GET", "HEAD"]),
            Route(webhook_path, telegram_webhook, methods=["POST"]),
        ]
    )

    config = uvicorn.Config(
        app=web_app,
        host="0.0.0.0",
        port=port,
        log_level="info",
        access_log=False,  # Saves CPU/log noise on free tiers
    )
    server = uvicorn.Server(config)

    async def register_webhook_after_bind() -> None:
        await asyncio.sleep(2)
        for attempt in range(1, 4):
            try:
                await ptb_app.bot.set_webhook(
                    url=full_webhook_url,
                    secret_token=secret_token,
                    allowed_updates=Update.ALL_TYPES,
                    drop_pending_updates=True,
                )
                logger.info("Webhook registered at %s", full_webhook_url)
                return
            except Exception as exc:
                logger.warning("Webhook registration attempt %d failed: %s", attempt, exc)
                await asyncio.sleep(3)

    async with ptb_app:
        await ptb_app.start()
        asyncio.create_task(register_webhook_after_bind())
        try:
            await server.serve()
        finally:
            await ptb_app.stop()


def main() -> None:
    """Entry point: automatically selects Webhook mode (cloud) or Polling mode (local/VPS)."""
    logger.info("Starting PantherClubSupport_bot using Gemini model: %s", GEMINI_MODEL)
    ptb_app = build_ptb_application()

    if WEBHOOK_URL:
        logger.info("Running in WEBHOOK mode on port %s", PORT)
        asyncio.run(run_webhook_mode(ptb_app, WEBHOOK_URL, PORT))
    else:
        logger.info("Running in POLLING mode (no WEBHOOK_URL detected)")
        ptb_app.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=True,
        )


if __name__ == "__main__":
    main()

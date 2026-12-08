import asyncio
import hashlib
import html
import io
import json
import logging
import os
import time
import urllib.parse
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import qrcode
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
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
logger = logging.getLogger("VIPHubBot")

# ---------------------------------------------------------------------------
# Environment Variables & VIP Payment / Channel Settings
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

UPI_ID = os.environ.get("UPI_ID", "Prince0858-a39@ybl").strip()
UPI_PAYEE_NAME = os.environ.get("UPI_PAYEE_NAME", "VIP HUB").strip()
CONTACT_ADMIN_URL = os.environ.get("CONTACT_ADMIN_URL", "https://t.me/RAJAx0088").strip()

# Admin ID aur VIP Channel ID
ADMIN_USER_ID = int(os.environ.get("ADMIN_USER_ID", "7768755432").strip())
VIP_CHANNEL_ID = int(os.environ.get("VIP_CHANNEL_ID", "-1003530585401").strip())

WEBHOOK_URL = (
    os.environ.get("WEBHOOK_URL", "").strip()
    or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
)
PORT = int(os.environ.get("PORT", "10000"))

MAX_USERS_IN_MEMORY = 500
SUBSCRIPTIONS_FILE = "vip_subscriptions.json"
IST = timezone(timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------------------
# VIP Plans Configuration (with exact days for auto-removal)
# ---------------------------------------------------------------------------
VIP_PLANS = {
    "plan_1w": {
        "button": "⚡ 1 WEEK • ₹29",
        "name": "1 Week",
        "amount": 29,
        "validity": "7 DAYS",
        "days": 7,
    },
    "plan_1m": {
        "button": "🌑 1 MONTH • ₹49",
        "name": "1 Month",
        "amount": 49,
        "validity": "30 DAYS",
        "days": 30,
    },
    "plan_3m": {
        "button": "💳 3 MONTHS • ₹99",
        "name": "3 Months",
        "amount": 99,
        "validity": "90 DAYS",
        "days": 90,
    },
    "plan_6m": {
        "button": "🔥 6 MONTHS • ₹199",
        "name": "6 Months",
        "amount": 199,
        "validity": "180 DAYS",
        "days": 180,
    },
    "plan_1y": {
        "button": "💎 1 YEAR • ₹399",
        "name": "1 Year",
        "amount": 399,
        "validity": "365 DAYS",
        "days": 365,
    },
}

# Track last selected plan per user for screenshot verification
user_active_orders: OrderedDict[int, dict] = OrderedDict()

# ---------------------------------------------------------------------------
# Subscription Storage Helpers
# ---------------------------------------------------------------------------
def load_subscriptions() -> dict[str, dict]:
    if not os.path.exists(SUBSCRIPTIONS_FILE):
        return {}
    try:
        with open(SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:
        logger.warning("Failed to read subscriptions file: %s", exc)
        return {}


def save_subscriptions(subs: dict[str, dict]) -> None:
    try:
        with open(SUBSCRIPTIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(subs, f, indent=2)
    except Exception as exc:
        logger.warning("Failed to save subscriptions file: %s", exc)


active_subscriptions: dict[str, dict] = load_subscriptions()

# ---------------------------------------------------------------------------
# Fixed Messages
# ---------------------------------------------------------------------------
WELCOME_MESSAGE = (
    "👑 *Welcome to VIP HUB BOT!* 👑\n\n"
    "🙏 नमस्ते! आपका VIP HUB BOT में हार्दिक स्वागत है।\n\n"
    "🏛 *HOW IT WORKS*\n"
    "1️⃣ CHOOSE A MEMBERSHIP PLAN\n"
    "2️⃣ COMPLETE PAYMENT VIA UPI\n"
    "3️⃣ SEND PAYMENT SCREENSHOT TO GET VIP ACCESS\n\n"
    "🚀 *Choose Your Plan & Get Started!*\n"
    "━━━━━━━━━━━━━━━━━━\n"
    "👑 VIP HUB BOT – Membership Portal"
)

HELP_MESSAGE = (
    "👑 *VIP HUB BOT – Help*\n\n"
    "• /start or /vip — VIP Membership Plans dekhne ke liye\n"
    "• Payment karne ke baad *SEND SCREENSHOT PROOF* par click karke apna screenshot bhejein.\n"
    "• Support ke liye *CONTACT ME* button par click karein."
)


def build_vip_keyboard() -> InlineKeyboardMarkup:
    """Create the inline keyboard with VIP plans and Contact Me button."""
    keyboard = [
        [
            InlineKeyboardButton(VIP_PLANS["plan_1w"]["button"], callback_data="plan_1w"),
            InlineKeyboardButton(VIP_PLANS["plan_1m"]["button"], callback_data="plan_1m"),
        ],
        [
            InlineKeyboardButton(VIP_PLANS["plan_3m"]["button"], callback_data="plan_3m"),
            InlineKeyboardButton(VIP_PLANS["plan_6m"]["button"], callback_data="plan_6m"),
        ],
        [
            InlineKeyboardButton(VIP_PLANS["plan_1y"]["button"], callback_data="plan_1y"),
        ],
        [
            InlineKeyboardButton("📞 CONTACT ME", url=CONTACT_ADMIN_URL),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def generate_upi_qr_image(amount: int, order_id: str, plan_name: str) -> io.BytesIO:
    """Generate a high-contrast UPI QR code image locked to the exact plan amount."""
    note = f"VIP {plan_name} - {order_id}"
    upi_params = {
        "pa": UPI_ID,
        "pn": UPI_PAYEE_NAME,
        "am": f"{amount:.2f}",
        "cu": "INR",
        "tn": note,
    }
    upi_uri = f"upi://pay?{urllib.parse.urlencode(upi_params)}"

    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=3,
    )
    qr.add_data(upi_uri)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")
    bio = io.BytesIO()
    bio.name = f"qr_{order_id}.png"
    img.save(bio, format="PNG")
    bio.seek(0)
    return bio


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------
async def send_safe_reply(
    update: Update,
    text: str,
    parse_mode: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if not update.effective_message:
        return
    try:
        await update.effective_message.reply_text(
            text, parse_mode=parse_mode, reply_markup=reply_markup
        )
    except BadRequest:
        await update.effective_message.reply_text(text, reply_markup=reply_markup)
    except RetryAfter as exc:
        await asyncio.sleep(float(exc.retry_after) + 0.5)
        await update.effective_message.reply_text(text, reply_markup=reply_markup)


# ---------------------------------------------------------------------------
# Background Expiry Checker (Auto-Remove Expired Members)
# ---------------------------------------------------------------------------
async def subscription_expiry_worker(ptb_app: Application) -> None:
    """Check every 60 seconds and remove users whose VIP plan has expired."""
    while True:
        try:
            now_ts = time.time()
            expired_user_ids: list[str] = []

            for uid_str, sub_data in list(active_subscriptions.items()):
                if now_ts >= sub_data.get("expires_at", 0):
                    expired_user_ids.append(uid_str)

            for uid_str in expired_user_ids:
                sub_data = active_subscriptions.pop(uid_str, None)
                save_subscriptions(active_subscriptions)
                target_uid = int(uid_str)

                if target_uid == ADMIN_USER_ID:
                    continue

                try:
                    # Ban and immediately unban = kicks user out without permanent block
                    await ptb_app.bot.ban_chat_member(
                        chat_id=VIP_CHANNEL_ID,
                        user_id=target_uid,
                    )
                    await asyncio.sleep(1)
                    await ptb_app.bot.unban_chat_member(
                        chat_id=VIP_CHANNEL_ID,
                        user_id=target_uid,
                        only_if_banned=True,
                    )
                    logger.info("Removed expired VIP user %s from channel.", target_uid)
                except Exception as exc:
                    logger.warning("Failed to kick expired user %s: %s", target_uid, exc)

                try:
                    plan_name = (sub_data or {}).get("plan_name", "VIP")
                    await ptb_app.bot.send_message(
                        chat_id=target_uid,
                        text=(
                            "⏰ *आपकी VIP Membership समाप्त हो गई है!*\n\n"
                            f"आपका *{plan_name}* प्लान पूरा हो चुका है, इसलिए आपको VIP Channel से हटा दिया गया है।\n\n"
                            "👇 दोबारा VIP Channel जॉइन करने के लिए नया प्लान चुनें:"
                        ),
                        parse_mode="Markdown",
                        reply_markup=build_vip_keyboard(),
                    )
                except Exception:
                    pass

        except Exception as exc:
            logger.error("Error in subscription_expiry_worker: %s", exc)

        await asyncio.sleep(60)


# ---------------------------------------------------------------------------
# Telegram Handlers (VIP Plans, QR, Screenshot Verification, Admin Approval)
# ---------------------------------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send VIP plans menu + welcome message."""
    user = update.effective_user
    if user:
        logger.info("User %s (%s) opened VIP HUB menu.", user.id, user.username)
    await send_safe_reply(
        update,
        WELCOME_MESSAGE,
        parse_mode="Markdown",
        reply_markup=build_vip_keyboard(),
    )


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle VIP plan selection, Send Proof prompt, AND Admin Approve/Reject buttons."""
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data

    # 1. Back to plans button
    if data == "back_to_plans":
        await query.answer()
        if query.message:
            await query.message.reply_text(
                WELCOME_MESSAGE,
                parse_mode="Markdown",
                reply_markup=build_vip_keyboard(),
            )
        return

    # 2. Send Screenshot Proof button
    if data.startswith("send_proof_"):
        await query.answer()
        if query.message:
            await query.message.reply_text(
                "📸 *Apna payment screenshot (photo) abhi isi chat mein bhejein!*\n\n"
                "Niche 📎 (Gallery/Pin) icon par click karke screenshot select karein aur send kar dein.",
                parse_mode="Markdown",
            )
        return

    # 3. Admin Approval / Rejection actions
    # Callback format: approve_<user_id>_<days>_<order_id> OR reject_<user_id>_<order_id>
    if data.startswith("approve_") or data.startswith("reject_"):
        clicker = query.from_user
        if not clicker or clicker.id != ADMIN_USER_ID:
            await query.answer("⛔ Only Admin can approve or reject payments.", show_alert=True)
            return

        parts = data.split("_")
        action = parts[0]

        if action == "approve" and len(parts) >= 4:
            target_user_id = int(parts[1])
            plan_days = int(parts[2])
            order_id = parts[3]

            try:
                # Unban first in case the user was previously removed after an expired plan
                try:
                    await context.bot.unban_chat_member(
                        chat_id=VIP_CHANNEL_ID,
                        user_id=target_user_id,
                        only_if_banned=True,
                    )
                except Exception:
                    pass

                invite = await context.bot.create_chat_invite_link(
                    chat_id=VIP_CHANNEL_ID,
                    member_limit=1,
                    name=f"VIP-{target_user_id}-{order_id}",
                )
                vip_link = invite.invite_link

                # Calculate expiry timestamp
                expires_at = time.time() + (plan_days * 86400)
                expiry_dt_ist = datetime.fromtimestamp(expires_at, tz=IST)
                expiry_str = expiry_dt_ist.strftime("%d %b %Y, %I:%M %p IST")

                active_subscriptions[str(target_user_id)] = {
                    "order_id": order_id,
                    "plan_name": f"{plan_days} Days VIP",
                    "days": plan_days,
                    "expires_at": expires_at,
                    "expiry_str": expiry_str,
                }
                save_subscriptions(active_subscriptions)

                await context.bot.send_message(
                    chat_id=target_user_id,
                    text=(
                        "🎉 <b>PAYMENT APPROVED!</b> 🎉\n\n"
                        f"🏷 <b>Order ID:</b> <code>{html.escape(order_id)}</code>\n"
                        f"⏳ <b>Validity:</b> {plan_days} Days (Expires: {html.escape(expiry_str)})\n"
                        "✅ Aapka payment verify ho gaya hai!\n\n"
                        "👇 Niche diye gaye button par click karke <b>VIP Channel</b> join karein "
                        "(Yeh link sirf <b>1 baar</b> kaam karega, join karte hi expire ho jayega):"
                    ),
                    parse_mode="HTML",
                    protect_content=True,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🔓 JOIN VIP CHANNEL NOW", url=vip_link)]]
                    ),
                )

                await query.answer("✅ Approved! Protected 1-time VIP link sent.")
                if query.message:
                    old_caption = html.escape(query.message.caption or "")
                    await query.message.edit_caption(
                        caption=(
                            f"{old_caption}\n\n"
                            f"✅ <b>STATUS: APPROVED ({plan_days} DAYS)</b>\n"
                            f"⏰ <b>Auto-Remove On:</b> {html.escape(expiry_str)}"
                        ),
                        parse_mode="HTML",
                    )
            except Exception as exc:
                logger.exception("Failed to create invite link or notify user: %s", exc)
                await query.answer("⚠️ Error! Check bot admin rights in VIP channel.", show_alert=True)
                if query.message:
                    await query.message.reply_text(
                        f"⚠️ Error creating VIP link: {exc}\n\n"
                        "Check karein ki bot aapke VIP channel mein Admin hai aur 'Invite Users via Link' + 'Ban Users' permission ON hai."
                    )
            return

        if action == "reject" and len(parts) >= 3:
            target_user_id = int(parts[1])
            order_id = parts[2]
            try:
                await context.bot.send_message(
                    chat_id=target_user_id,
                    text=(
                        "❌ <b>PAYMENT REJECTED</b>\n\n"
                        f"🏷 <b>Order ID:</b> <code>{html.escape(order_id)}</code>\n"
                        "Aapka payment screenshot verify nahi ho paya. "
                        "Kripya sahi payment screenshot bhejein ya Admin (@RAJAx0088) se sampark karein."
                    ),
                    parse_mode="HTML",
                )
            except Exception:
                pass

            await query.answer("❌ Payment Rejected.")
            if query.message:
                old_caption = html.escape(query.message.caption or "")
                await query.message.edit_caption(
                    caption=f"{old_caption}\n\n❌ <b>STATUS: REJECTED</b>",
                    parse_mode="HTML",
                )
            return

    # 4. User selected a VIP Plan -> Generate dynamic UPI QR
    plan = VIP_PLANS.get(data)
    if not plan or not query.message:
        await query.answer()
        return

    await query.answer()
    order_id = uuid.uuid4().hex[:10].upper()

    user = query.from_user
    if user:
        user_active_orders[user.id] = {
            "order_id": order_id,
            "plan_name": plan["name"],
            "amount": plan["amount"],
            "validity": plan["validity"],
            "days": plan["days"],
        }
        if len(user_active_orders) > MAX_USERS_IN_MEMORY:
            user_active_orders.popitem(last=False)

    qr_bio = generate_upi_qr_image(
        amount=plan["amount"],
        order_id=order_id,
        plan_name=plan["name"],
    )

    caption = (
        f"💰 *AMOUNT:* ₹{plan['amount']}\n"
        f"📦 *PLAN:* {plan['name']}\n"
        f"⏰ *VALIDITY:* {plan['validity']}\n\n"
        f"🏷 *ORDER ID:* `{order_id}`\n\n"
        f"📋 *PAYMENT INSTRUCTIONS:*\n"
        f"1️⃣ SCAN THE QR CODE ABOVE (GPay / PhonePe / Paytm / Any UPI)\n"
        f"2️⃣ COMPLETE THE PAYMENT OF *₹{plan['amount']}*\n"
        f"3️⃣ CLICK ON *SEND SCREENSHOT PROOF* BELOW 📸"
    )

    action_buttons = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ SEND SCREENSHOT PROOF", callback_data=f"send_proof_{order_id}")],
            [InlineKeyboardButton("🔙 CHANGE PLAN", callback_data="back_to_plans")],
        ]
    )

    await query.message.reply_photo(
        photo=qr_bio,
        caption=caption,
        parse_mode="Markdown",
        reply_markup=action_buttons,
    )


async def handle_payment_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Receive user's payment screenshot (photo or image file) and forward to Admin."""
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or not chat or chat.type != ChatType.PRIVATE:
        return

    if not message.photo and not message.document:
        return

    order_info = user_active_orders.get(user.id)
    if order_info:
        order_id = order_info["order_id"]
        plan_days = order_info["days"]
        plan_text = f"{order_info['plan_name']} (₹{order_info['amount']} • {order_info['validity']})"
    else:
        order_id = uuid.uuid4().hex[:10].upper()
        plan_days = 7  # Default fallback 7 days if user sent screenshot without clicking a plan
        plan_text = "Not selected (Default 7 Days)"

    user_caption = html.escape((message.caption or "").strip())
    username_str = f"@{html.escape(user.username)}" if user.username else "No Username"
    full_name = html.escape(user.full_name or "User")

    admin_caption = (
        "🔔 <b>NEW PAYMENT SCREENSHOT RECEIVED</b>\n\n"
        f"👤 <b>User:</b> {full_name} ({username_str})\n"
        f"🆔 <b>User ID:</b> <code>{user.id}</code>\n"
        f"📦 <b>Plan:</b> {html.escape(plan_text)}\n"
        f"🏷 <b>Order ID:</b> <code>{order_id}</code>"
    )
    if user_caption:
        admin_caption += f"\n📝 <b>Note:</b> {user_caption}"

    admin_keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ APPROVE ({plan_days} DAYS) & SEND LINK",
                    callback_data=f"approve_{user.id}_{plan_days}_{order_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ REJECT",
                    callback_data=f"reject_{user.id}_{order_id}",
                )
            ],
        ]
    )

    try:
        if message.photo:
            largest_photo = message.photo[-1]
            await context.bot.send_photo(
                chat_id=ADMIN_USER_ID,
                photo=largest_photo.file_id,
                caption=admin_caption,
                parse_mode="HTML",
                reply_markup=admin_keyboard,
            )
        elif message.document:
            await context.bot.send_document(
                chat_id=ADMIN_USER_ID,
                document=message.document.file_id,
                caption=admin_caption,
                parse_mode="HTML",
                reply_markup=admin_keyboard,
            )

        await send_safe_reply(
            update,
            "⏳ <b>Screenshot Received!</b>\n\n"
            f"🏷 <b>Order ID:</b> <code>{order_id}</code>\n"
            "Aapka payment screenshot verification ke liye bhej diya gaya hai. "
            "Verify hote hi aapko <b>VIP Channel ka link</b> yahin mil jayega!",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.exception("Failed to forward screenshot to admin (ADMIN_USER_ID=%s): %s", ADMIN_USER_ID, exc)
        await send_safe_reply(
            update,
            f"⚠️ Screenshot forward karne mein error aaya: {exc}\n\n"
            "Kripya direct @RAJAx0088 ko screenshot bhej dein!",
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_safe_reply(
        update,
        HELP_MESSAGE,
        parse_mode="Markdown",
        reply_markup=build_vip_keyboard(),
    )


async def handle_fallback_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ignore random AI chat; only show fixed VIP menu instructions in private chat."""
    chat = update.effective_chat
    if not chat or chat.type != ChatType.PRIVATE:
        return

    await send_safe_reply(
        update,
        "👇 VIP Membership lene ke liye niche diye gaye plans mein se koi ek chunein, "
        "ya payment karne ke baad apna *Screenshot (Photo)* bhejein:",
        parse_mode="Markdown",
        reply_markup=build_vip_keyboard(),
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning("Transient Telegram network error: %s", err)
        return
    logger.error("Unhandled Telegram exception:", exc_info=err)


# ---------------------------------------------------------------------------
# Application Builder & Runners (Webhook + Polling)
# ---------------------------------------------------------------------------
def build_ptb_application() -> Application:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler(["start", "vip", "plans"], start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.Document.IMAGE) & ~filters.COMMAND,
            handle_payment_screenshot,
        )
    )
    app.add_handler(
        MessageHandler(~filters.PHOTO & ~filters.Document.IMAGE & ~filters.COMMAND, handle_fallback_message)
    )
    app.add_error_handler(error_handler)
    return app


async def run_webhook_mode(ptb_app: Application, base_url: str, port: int) -> None:
    webhook_path = "/telegram"
    full_webhook_url = f"{base_url.rstrip('/')}{webhook_path}"
    secret_token = hashlib.sha256(
        f"{TELEGRAM_BOT_TOKEN}:viphub_webhook".encode()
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
        return PlainTextResponse("VIP HUB BOT is alive!")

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
        access_log=False,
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
        asyncio.create_task(subscription_expiry_worker(ptb_app))
        try:
            await server.serve()
        finally:
            await ptb_app.stop()


def main() -> None:
    logger.info("Starting VIP HUB BOT (Auto-Expiry Membership Mode)")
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

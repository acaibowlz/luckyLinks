import json
import logging
import os
import random
import sys

import psycopg
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import MessageLimit, ParseMode
from telegram.error import TelegramError
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

### Config ###
load_dotenv()

TG_TOKEN = os.getenv("TG_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
PASSWORD = os.getenv("PASSWORD")
DEVELOPER_CHAT_ID = os.getenv("DEVELOPER_CHAT_ID")


### Postgres Setup ###
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'unverified'
);
CREATE TABLE IF NOT EXISTS links (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users (user_id),
    link TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS links_user_id_idx ON links (user_id);
"""


def db_connection():
    """Open a connection, closed on leaving the `with` block.

    Autocommit, so a failed Telegram reply doesn't roll back the write before it.
    """
    return psycopg.connect(DATABASE_URL, autocommit=True)


def get_status(db, user_id):
    """Return the user's status, or None if they haven't started the bot."""
    row = db.execute("SELECT status FROM users WHERE user_id = %s", (user_id,)).fetchone()
    return row[0] if row else None


### Logging Setup ###
class JsonFormatter(logging.Formatter):
    """One JSON object per line, so Railway reads the level and keeps tracebacks in one entry."""

    LEVELS = {"WARNING": "warn", "CRITICAL": "error"}  # Railway's names, where they differ

    def format(self, record):
        level = self.LEVELS.get(record.levelname, record.levelname.lower())
        return json.dumps({"level": level, "message": super().format(record)}, ensure_ascii=False)


# On the root logger, so warnings and errors from libraries are formatted too.
stream_handler = logging.StreamHandler(stream=sys.stdout)
stream_handler.setFormatter(JsonFormatter())
logging.basicConfig(level=logging.WARNING, handlers=[stream_handler])

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Keep at WARNING or above: httpx's INFO lines include the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)


### Bot Handlers ###
async def handle_invalid_attempt(update: Update, attempt_type: str, context: ContextTypes.DEFAULT_TYPE = None) -> None:
    if attempt_type == "not_started":
        await update.effective_message.reply_text("You need to start the bot first using /start.")
    elif attempt_type == "not_verified":
        await update.effective_message.reply_text(
            "You need to be verified to use this command. Please use /verify <password> first."
        )
        message = (
            f"*Someone is UNLUCKY...*\n\n"
            f"*Type*: Failed attempt to use advanced commands.\n"
            f"*User*: [{update.effective_user.first_name}](tg://user?id={update.effective_user.id})\n"
            f"*Message Sent*: {update.effective_message.text or 'Non-text message'}\n"
        )
        await context.bot.send_message(chat_id=DEVELOPER_CHAT_ID, text=message, parse_mode=ParseMode.MARKDOWN)
    elif attempt_type == "failed_verification":
        await update.effective_message.reply_text("Invalid password. Please try again.")
        message = (
            f"*Someone is UNLUCKY...*\n\n"
            f"*Type*: Invalid Verification\n"
            f"*User*: [{update.effective_user.first_name}](tg://user?id={update.effective_user.id})\n"
            f"*Message Sent*: {update.effective_message.text or 'Non-text message'}\n"
        )
        await context.bot.send_message(chat_id=DEVELOPER_CHAT_ID, text=message, parse_mode=ParseMode.MARKDOWN)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        result = db.execute("INSERT INTO users (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (user_id,))
        if result.rowcount == 0:
            await update.effective_message.reply_text("You already joined LUCKY LINKS.")
            return
        logger.info(f"New user joined (user id: {user_id})")

    await update.effective_message.reply_text("Welcome to LUCKY LINKS. Please use /verify <password> to proceed.")
    await context.bot.send_message(
        chat_id=DEVELOPER_CHAT_ID,
        text=f"[{update.effective_user.full_name}](tg://user?id={user_id}) joined LUCKY LINKS.",
        parse_mode=ParseMode.MARKDOWN,
    )


async def verify(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        status = get_status(db, user_id)
        if status is None:
            await handle_invalid_attempt(update, "not_started")
            return
        if status == "verified":
            await update.effective_message.reply_text("You are already verified!")
            return

        password = context.args[0] if context.args else None
        if password is None:
            await update.effective_message.reply_text("Please enter a password.")
            return
        if password != PASSWORD:
            await handle_invalid_attempt(update, "failed_verification", context)
            logger.info(f"Invalid verification occurred (user id: {user_id})")
            return

        db.execute("UPDATE users SET status = 'verified' WHERE user_id = %s", (user_id,))
        logger.info(f"User verified (user id: {user_id})")

    await update.effective_message.reply_text("Verification successful!")


async def new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        status = get_status(db, user_id)
        if status is None:
            await handle_invalid_attempt(update, "not_started")
            return
        if status != "verified":
            await handle_invalid_attempt(update, "not_verified", context)
            return

        link = context.args[0] if context.args else None
        if link is None:
            await update.effective_message.reply_text("Please provide a link.")
            return
        db.execute("INSERT INTO links (user_id, link) VALUES (%s, %s)", (user_id, link))
        logger.info(f"Link added: {link} (user id: {user_id})")

    await update.effective_message.reply_text("Link added successfully.")


async def delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        status = get_status(db, user_id)
        if status is None:
            await handle_invalid_attempt(update, "not_started")
            return
        if status != "verified":
            await handle_invalid_attempt(update, "not_verified", context)
            return

        link = context.args[0] if context.args else None
        if link is None:
            await update.effective_message.reply_text("Please provide a link.")
            return
        result = db.execute(
            "DELETE FROM links WHERE id = (SELECT min(id) FROM links WHERE user_id = %s AND link = %s)",
            (user_id, link),
        )

        if result.rowcount > 0:
            logger.info(f"Link deleted: {link} (user id: {user_id})")
            await update.effective_message.reply_text("Link deleted successfully.")
        else:
            await update.effective_message.reply_text("Link not found.")


async def lucky(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        status = get_status(db, user_id)
        if status is None:
            await handle_invalid_attempt(update, "not_started")
            return
        if status != "verified":
            await handle_invalid_attempt(update, "not_verified", context)
            return

        row = db.execute("SELECT link FROM links WHERE user_id = %s ORDER BY random() LIMIT 1", (user_id,)).fetchone()
        if row is None:
            await update.effective_message.reply_text("You have no links saved.")
            return

        link = row[0]
        logger.info(f"Lucky link: {link} (user id: {user_id})")

    await update.effective_message.reply_text(link)


async def dedup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        status = get_status(db, user_id)
        if status is None:
            await handle_invalid_attempt(update, "not_started")
            return
        if status != "verified":
            await handle_invalid_attempt(update, "not_verified", context)
            return

        deleted = db.execute(
            """
            DELETE FROM links a USING links b
            WHERE a.user_id = %s AND b.user_id = a.user_id AND b.link = a.link AND b.id < a.id
            """,
            (user_id,),
        ).rowcount
        remaining = db.execute("SELECT count(*) FROM links WHERE user_id = %s", (user_id,)).fetchone()[0]
        logger.info(f"Dedup: {deleted} entries deleted, current count={remaining} (user id: {user_id})")

    await update.effective_message.reply_text(f"Deleted duplicates: {deleted}. Remaining links: {remaining}.")


async def search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id

    with db_connection() as db:
        status = get_status(db, user_id)
        if status is None:
            await handle_invalid_attempt(update, "not_started")
            return
        if status != "verified":
            await handle_invalid_attempt(update, "not_verified", context)
            return

        search_term = context.args[0] if context.args else None
        if search_term is None:
            await update.effective_message.reply_text("Please provide a keyword to search.")
            return

        results = db.execute(
            "SELECT link FROM links WHERE user_id = %s AND link ~* %s ORDER BY id", (user_id, search_term)
        ).fetchall()
        if not results:
            await update.effective_message.reply_text("No matching links found.")
            return
        else:
            # Plain text: Markdown would choke on the underscores in URLs.
            message = "These links are FEELING LUCKY:\n\n"
            for (link,) in results:
                line = f"• {link}\n"
                if len(message) + len(line) > MessageLimit.MAX_TEXT_LENGTH:
                    await update.effective_message.reply_text(message)
                    message = ""
                message += line
            await update.effective_message.reply_text(message)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    help_text = (
        "Here are the commands you can use:\n\n"
        "/start - Join LUCKY LINKS.\n"
        "/verify <password> - Verify yourself.\n"
        "/new <link> - Add a new link (available only to verified users).\n"
        "/delete <link> - Delete a specific link (available only to verified users).\n"
        "/lucky - Receive a LUCKY LINK (available only to verified users).\n"
        "/dedup - Delete duplicate links (available only to verified users).\n"
        "/search <keyword> - Search for links containing a keyword (available only to verified users).\n"
        "/help - Show this help message."
    )
    await update.effective_message.reply_text(help_text)


async def error_simulator(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    raise Exception("This is a simulated exception.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    responses = ["You feeling LUCKY?", "Send me a LINK!"]
    await update.effective_message.reply_text(random.choice(responses))


async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text("Unknown command. Type /help for more info.")


async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Log first: the alert below fails too when Telegram is unreachable.
    logger.error(f"{context.error}", exc_info=context.error)

    if update and update.effective_message:
        user_id = update.effective_user.id
        first_name = update.effective_user.first_name
        chat_id = update.effective_chat.id
        message = update.effective_message.text or "Non-text message"
        error_message = (
            f"🚨 *Bot Error Alert* 🚨\n\n"
            f"*Exception: * `{context.error}`\n"
            f"*User: * [{first_name}](tg://user?id={user_id})\n"
            f"*Chat ID: * `{chat_id}`\n"
            f"*Message Sent: * `{message}`\n"
        )
    else:
        error_message = f"🚨 *Bot Error Alert* 🚨\n\n*Exception :* `{context.error}`\n"

    try:
        await context.bot.send_message(chat_id=DEVELOPER_CHAT_ID, text=error_message, parse_mode=ParseMode.MARKDOWN)
    except TelegramError as e:
        logger.warning(f"Failed to send error alert: {e}")


def main():
    with db_connection() as db:
        db.execute(SCHEMA)

    app = ApplicationBuilder().token(TG_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("verify", verify))
    app.add_handler(CommandHandler("new", new))
    app.add_handler(CommandHandler("delete", delete))
    app.add_handler(CommandHandler("lucky", lucky))
    app.add_handler(CommandHandler("dedup", dedup))
    app.add_handler(CommandHandler("search", search))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("error", error_simulator))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    app.add_error_handler(error_handler)
    app.run_polling()


if __name__ == "__main__":
    main()

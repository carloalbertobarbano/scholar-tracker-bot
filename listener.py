"""Always-on Telegram listener: answers /report with a fresh citation report.

Only the configured chat (conf.json chat_id) is served; everyone else is ignored.
Run it from the data directory, like main.py.
"""
import datetime as dt
import traceback
from html import escape

import telebot
from sqlitedict import SqliteDict
from telebot.types import BotCommand

import main as core
from storage import History

FRESH_MINUTES = 10   # reuse a run this recent instead of fetching Scholar again

HELP = (
    "📊 <b>Scholar citation tracker</b>\n\n"
    "/report: fetch the latest numbers and send the full report with charts\n"
    "/help: show this message\n\n"
    "I also send an update when you get new citations, and the weekly report on {day}s."
)


def build_and_send(config, bot):
    """Fetch (unless a very recent run exists), then send changes and the report."""
    now = dt.datetime.now()
    sender = core.Sender(config, bot=bot)
    theme = config.get('chart_theme', 'dark')
    with core.run_lock():
        db = SqliteDict(core.DB_PATH, autocommit=True)
        history = History(core.DB_PATH)
        try:
            note, new_ids, deltas = None, [], {}
            latest = history.latest_run()
            if latest is None or now - latest[0] > dt.timedelta(minutes=FRESH_MINUTES):
                try:
                    new_ids, deltas = core.update(config, db, history, now)
                except Exception as e:  # Scholar unreachable or blocking: fall back to saved data
                    traceback.print_exc()
                    if latest is None:
                        raise
                    note = (f"Couldn't reach Google Scholar ({type(e).__name__}), "
                            f"so this report uses data from {latest[0]:%d %b, %H:%M}.")
            report, _ = core.load_report(history, now.date())
            found = core.find_citers(config, history, deltas, now.date()) if note is None else {}
            core.send_changes(sender, report, new_ids, deltas, found)
            core.send_report(sender, report, core.CHARTS_DIR, theme,
                             title="Citation report", note=note)
        finally:
            db.commit()
            db.close()
            history.close()


def run():
    config = core.load_config()
    owner = str(config['chat_id'])
    weekday = dt.date(2024, 1, 1 + int(config.get('summary_weekday', 0)))  # 2024-01-01 is a Monday
    help_text = HELP.format(day=f"{weekday:%A}")
    bot = telebot.TeleBot(config['token'], parse_mode="html")
    bot.set_my_commands([
        BotCommand("report", "Send the citation report now"),
        BotCommand("help", "What this bot can do"),
    ])

    def from_owner(message):
        return str(message.chat.id) == owner

    @bot.message_handler(commands=["start", "help"], func=from_owner)
    def on_help(message):
        bot.send_message(message.chat.id, help_text)

    @bot.message_handler(commands=["report"], func=from_owner)
    def on_report(message):
        bot.send_chat_action(message.chat.id, "upload_photo")
        bot.send_message(message.chat.id, "⏳ Building your report…")
        try:
            build_and_send(config, bot)
        except Exception as e:
            traceback.print_exc()
            bot.send_message(message.chat.id,
                             f"Sorry, I couldn't build the report: <code>{escape(str(e))}</code>")

    print("Listening for commands", flush=True)
    bot.infinity_polling(timeout=30, long_polling_timeout=30, skip_pending=True)


if __name__ == "__main__":
    run()

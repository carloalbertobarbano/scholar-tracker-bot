"""Daily run: fetch the profile, record it, report changes, send the weekly summary.

The pieces (update, load_report, send_report) are shared with listener.py,
which answers /report in Telegram.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import html
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

import telebot
from telebot.types import InputMediaPhoto
from scholarly import scholarly
from scholarly.data_types import Author, AuthorSource
from sqlitedict import SqliteDict

import charts
import citers
import forecast
import messages
from storage import History

DB_PATH = './data/db.sqlite'
CHARTS_DIR = Path('./data/charts')
LOCK_PATH = './data/.run.lock'


def parse_args():
    ap = argparse.ArgumentParser(description="Track Google Scholar citations and report to Telegram.")
    ap.add_argument('--summary', action='store_true',
                    help="send the graphical summary now, regardless of the schedule")
    ap.add_argument('--dry-run', action='store_true',
                    help="work on a copy of the database, print messages instead of sending them, "
                         "and write charts to --out")
    ap.add_argument('--out', default='./data/preview', help="chart directory for --dry-run")
    ap.add_argument('--theme', choices=['dark', 'light'],
                    help="chart theme (default: chart_theme in conf.json, else dark)")
    return ap.parse_args()


def load_config():
    return json.load(open('./conf.json'))


@contextlib.contextmanager
def run_lock():
    """Serialise runs (daily timer, /report) that touch the database."""
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with open(LOCK_PATH, 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def fetch_author(author_id):
    author = Author(scholar_id=author_id, container_type="Author")
    author['filled'] = []
    author['source'] = AuthorSource.AUTHOR_PROFILE_PAGE
    return scholarly.fill(author)


def parse_year(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def update(config, db, history, run_at):
    """Fetch the profile, record everything, and return (new_ids, deltas) vs the stored state."""
    author = fetch_author(config['author_id'])
    print(f"Total citations: {author['citedby']}")
    # Scholar gives a paper a new id when e.g. the published version replaces the
    # preprint: keep its history instead of treating it as a new paper.
    current = {p['author_pub_id']: p['bib']['title'] for p in author['publications']}
    for old_id, new_id in history.replaced_pubs(current).items():
        print(f"{old_id} was replaced by {new_id}, moving its history: {current[new_id]}")
        if old_id in db:
            if new_id not in db:
                db[new_id] = db[old_id]
            del db[old_id]
        history.rename_pub(old_id, new_id)

    new_ids, deltas = [], {}
    for publication in author['publications']:
        pid = publication['author_pub_id']
        title = publication['bib']['title']
        citations = publication['num_citations']
        year = parse_year(publication['bib'].get('pub_year'))
        # same table and format the original bot used
        entry = {'title': title, 'citations': citations, 'year': year if year is not None else 'N/A'}
        if pid not in db:
            new_ids.append(pid)
            db[pid] = entry
        elif db[pid]['citations'] != citations:
            deltas[pid] = citations - db[pid]['citations']
            db[pid] = entry
    history.record_run(run_at, author, {p['author_pub_id']: p for p in author['publications']})
    return new_ids, deltas


def load_report(history, today):
    """Build the report from the most recent saved run."""
    latest = history.latest_run()
    if latest is None:
        raise RuntimeError("no saved run yet")
    run_at, author = latest
    report = forecast.build_report(
        today,
        {'citedby': author['citedby'], 'hindex': author.get('hindex'),
         'i10index': author.get('i10index'), 'cites_per_year': author.get('cites_per_year', {})},
        history.pubs_on(run_at.date()),
        history.pub_series(),
        history.author_series(),
    )
    return report, run_at


def find_citers(config, history, deltas, today):
    """Papers citing the ones that just gained citations (see citers.py)."""
    if not config.get('report_citers', True):
        return {}
    latest = history.latest_run()
    surname = citers.surname_of(latest[1].get('name')) if latest else None
    return citers.find_new(history, deltas, surname, today, api_key=config.get('openalex_api_key'))


def send_changes(sender, report, new_ids, deltas, found=None):
    by_id = {p.pub_id: p for p in report.papers}
    text = messages.daily(report,
                          [by_id[pid] for pid in new_ids if pid in by_id],
                          [(by_id[pid], d) for pid, d in deltas.items() if pid in by_id],
                          found)
    if text:
        sender.text(text)


def send_report(sender, report, charts_dir, theme, title="Weekly citation report", note=None):
    sender.text(messages.summary(report, title=title, note=note))
    sender.photos(charts.render_all(report, charts_dir, theme))


def summary_due(history, today, weekday):
    last = history.get_meta('last_summary')
    if last is None:
        return True
    last = dt.date.fromisoformat(last)
    if last == today:
        return False
    return today.weekday() == weekday or (today - last).days >= 7


class Sender:
    def __init__(self, config, dry_run=False, bot=None):
        self.dry_run = dry_run
        self.chat_id = config['chat_id']
        if dry_run:
            self.bot = None
        else:
            self.bot = bot or telebot.TeleBot(token=config['token'], parse_mode="html")

    def text(self, text):
        for chunk in messages.split(text):
            if self.dry_run:
                print("----- message -----\n" + chunk)
                continue
            try:
                self.bot.send_message(chat_id=self.chat_id, text=chunk,
                                      disable_web_page_preview=True)
            except telebot.apihelper.ApiTelegramException as e:
                if "parse" not in str(e).lower():
                    raise
                # never lose a report to a formatting problem: resend as plain text
                print(f"Telegram rejected the formatting ({e}); sent as plain text")
                plain = html.unescape(re.sub(r"<[^>]+>", "", chunk))
                self.bot.send_message(chat_id=self.chat_id, text=plain, parse_mode="",
                                      disable_web_page_preview=True)

    def photos(self, paths):
        if not paths:
            return
        if self.dry_run:
            print("----- charts -----\n" + "\n".join(str(p) for p in paths))
            return
        files = [open(p, 'rb') for p in paths]
        try:
            self.bot.send_media_group(chat_id=self.chat_id,
                                      media=[InputMediaPhoto(f) for f in files])
        finally:
            for f in files:
                f.close()


def main():
    args = parse_args()
    os.makedirs('./data', exist_ok=True)
    config = load_config()
    run_at = dt.datetime.now()
    today = run_at.date()
    theme = args.theme or config.get('chart_theme', 'dark')

    db_path, charts_dir, tmp = DB_PATH, CHARTS_DIR, None
    if args.dry_run:
        tmp = tempfile.mkdtemp(prefix='scholar-tracker-')
        db_path = os.path.join(tmp, 'db.sqlite')
        if os.path.exists(DB_PATH):
            shutil.copy(DB_PATH, db_path)
        charts_dir = Path(args.out)

    with run_lock():
        db = SqliteDict(db_path, autocommit=True)
        history = History(db_path)
        try:
            sender = Sender(config, args.dry_run)
            new_ids, deltas = update(config, db, history, run_at)
            report, _ = load_report(history, today)
            send_changes(sender, report, new_ids, deltas, find_citers(config, history, deltas, today))
            if args.summary or summary_due(history, today, int(config.get('summary_weekday', 0))):
                send_report(sender, report, charts_dir, theme)
                history.set_meta('last_summary', today.isoformat())
        finally:
            db.commit()
            db.close()
            history.close()
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    main()

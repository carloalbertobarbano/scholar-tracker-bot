"""Citation history, stored next to the existing SqliteDict table in data/db.sqlite.

The SqliteDict table ("unnamed") keeps the latest state per publication and is
left untouched for compatibility. The tables below keep everything fetched on
every run, so trends are built from our own observations over time.
"""
import datetime as dt
import json
import re
import sqlite3
from collections import defaultdict

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_at      TEXT PRIMARY KEY,   -- ISO timestamp of the fetch
    date        TEXT NOT NULL,
    citedby     INTEGER,
    citedby5y   INTEGER,
    hindex      INTEGER,
    hindex5y    INTEGER,
    i10index    INTEGER,
    i10index5y  INTEGER,
    n_pubs      INTEGER,
    author_json TEXT                -- full author record minus the publication list
);
CREATE TABLE IF NOT EXISTS pub_snapshots (
    date      TEXT    NOT NULL,     -- one row per paper per day (latest run wins)
    pub_id    TEXT    NOT NULL,
    citations INTEGER NOT NULL,
    PRIMARY KEY (date, pub_id)
);
CREATE TABLE IF NOT EXISTS publications (
    pub_id     TEXT PRIMARY KEY,
    title      TEXT,
    year       INTEGER,
    citation   TEXT,                -- venue string as shown on the profile
    first_seen TEXT,
    last_seen  TEXT,
    bib_json   TEXT
);
CREATE TABLE IF NOT EXISTS openalex_works (
    pub_id     TEXT PRIMARY KEY,
    work_ids   TEXT NOT NULL,       -- JSON list of OpenAlex ids matching the paper ([] = not found)
    matched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS citing_works (
    pub_id     TEXT NOT NULL,       -- our paper
    work_id    TEXT NOT NULL,       -- OpenAlex id of the paper citing it
    title      TEXT,
    authors    TEXT,                -- JSON list
    venue      TEXT,
    year       INTEGER,
    url        TEXT,
    first_seen TEXT NOT NULL,
    PRIMARY KEY (pub_id, work_id)
);
CREATE TABLE IF NOT EXISTS citer_pending (
    pub_id  TEXT PRIMARY KEY,       -- Scholar citations OpenAlex couldn't show yet
    pending INTEGER NOT NULL,
    since   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

AUTHOR_FIELDS = ("citedby", "citedby5y", "hindex", "hindex5y", "i10index", "i10index5y")


def _jsonable(obj):
    return json.loads(json.dumps(obj, default=str))


class History:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # --- writes -----------------------------------------------------------

    def record_run(self, run_at, author, pubs):
        """Save everything fetched in one run. pubs: {pub_id: publication dict from scholarly}."""
        date = run_at.date().isoformat()
        author_info = {k: v for k, v in dict(author).items() if k != "publications"}
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_at.isoformat(timespec="seconds"), date,
                 *(author.get(f) for f in AUTHOR_FIELDS), len(pubs),
                 json.dumps(_jsonable(author_info))),
            )
            for pid, p in pubs.items():
                bib = p.get("bib", {})
                self.conn.execute(
                    "INSERT OR REPLACE INTO pub_snapshots VALUES (?, ?, ?)",
                    (date, pid, int(p.get("num_citations", 0))))
                self.conn.execute(
                    """INSERT INTO publications VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(pub_id) DO UPDATE SET title=excluded.title, year=excluded.year,
                         citation=excluded.citation, last_seen=excluded.last_seen,
                         bib_json=excluded.bib_json""",
                    (pid, bib.get("title"), _year(bib.get("pub_year")), bib.get("citation"),
                     date, date, json.dumps(_jsonable(bib))))

    def record_pubs(self, date, citations_by_pub, overwrite=True):
        """Store bare citation counts for one date (used by backfill)."""
        verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
        with self.conn:
            self.conn.executemany(
                f"{verb} INTO pub_snapshots (date, pub_id, citations) VALUES (?, ?, ?)",
                [(date.isoformat(), pid, int(c)) for pid, c in citations_by_pub.items()],
            )

    def set_meta(self, key, value):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))

    def rename_pub(self, old_id, new_id):
        """Move everything recorded under old_id to new_id. Rows new_id already has win."""
        with self.conn:
            first_seen = self.conn.execute(
                "SELECT first_seen FROM publications WHERE pub_id = ?", (old_id,)).fetchone()
            for table in ("publications", "pub_snapshots", "citing_works", "citer_pending"):
                self.conn.execute(f"UPDATE OR IGNORE {table} SET pub_id = ? WHERE pub_id = ?",
                                  (new_id, old_id))
                self.conn.execute(f"DELETE FROM {table} WHERE pub_id = ?", (old_id,))
            if first_seen:
                self.conn.execute("UPDATE publications SET first_seen = ? WHERE pub_id = ?",
                                  (first_seen[0], new_id))
            # match again on OpenAlex: the new version may be a separate work there
            self.conn.execute("DELETE FROM openalex_works WHERE pub_id IN (?, ?)", (old_id, new_id))

    def set_openalex_works(self, pub_id, work_ids, date):
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO openalex_works VALUES (?, ?, ?)",
                              (pub_id, json.dumps(work_ids), date.isoformat()))

    def add_citers(self, pub_id, citers, date):
        """Store citing works; ones already known keep their first_seen date."""
        with self.conn:
            self.conn.executemany(
                "INSERT OR IGNORE INTO citing_works VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(pub_id, c.work_id, c.title, json.dumps(c.authors), c.venue, c.year, c.url,
                  date.isoformat()) for c in citers])

    def set_pending_citers(self, pub_id, pending, since):
        with self.conn:
            if pending > 0:
                self.conn.execute("INSERT OR REPLACE INTO citer_pending VALUES (?, ?, ?)",
                                  (pub_id, pending, since.isoformat()))
            else:
                self.conn.execute("DELETE FROM citer_pending WHERE pub_id = ?", (pub_id,))

    # --- reads ------------------------------------------------------------

    def get_meta(self, key, default=None):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def pub_series(self):
        """{pub_id: [(date, citations), ...]} sorted by date."""
        series = defaultdict(list)
        for d, pid, c in self.conn.execute(
                "SELECT date, pub_id, citations FROM pub_snapshots ORDER BY date"):
            series[pid].append((dt.date.fromisoformat(d), c))
        return dict(series)

    def author_series(self):
        """[(date, citedby)] using the latest run of each day."""
        rows = self.conn.execute(
            """SELECT date, citedby FROM runs r
               WHERE run_at = (SELECT MAX(run_at) FROM runs WHERE date = r.date)
                 AND citedby IS NOT NULL
               ORDER BY date""").fetchall()
        return [(dt.date.fromisoformat(d), c) for d, c in rows]

    def latest_run(self):
        """(run_at datetime, author record dict) of the most recent run, or None."""
        row = self.conn.execute(
            "SELECT run_at, author_json FROM runs ORDER BY run_at DESC LIMIT 1").fetchone()
        if not row:
            return None
        return dt.datetime.fromisoformat(row[0]), json.loads(row[1])

    def pubs_on(self, date):
        """{pub_id: {'title', 'year', 'citations'}} for papers seen on `date`."""
        rows = self.conn.execute(
            """SELECT s.pub_id, p.title, p.year, s.citations
               FROM pub_snapshots s JOIN publications p ON p.pub_id = s.pub_id
               WHERE s.date = ?""", (date.isoformat(),)).fetchall()
        return {pid: {"title": t, "year": y, "citations": c} for pid, t, y, c in rows}

    def replaced_pubs(self, current):
        """{old_id: new_id} for entries Scholar replaced (e.g. a preprint by its published version).

        current: {pub_id: title} on the profile now. An entry counts as replaced when it
        is gone from the profile and exactly one entry with the same title appeared after
        it was last seen. Anything ambiguous is left alone.
        """
        known = {pid: (title, first, last) for pid, title, first, last in self.conn.execute(
            "SELECT pub_id, title, first_seen, last_seen FROM publications")}
        gone, here = defaultdict(list), defaultdict(list)
        for pid, (title, _, last) in known.items():
            if pid not in current:
                gone[norm_title(title)].append((pid, last))
        for pid, title in current.items():
            here[norm_title(title)].append(pid)
        out = {}
        for title, olds in gone.items():
            if not title or len(olds) != 1:
                continue
            old_id, last_seen = olds[0]
            newer = [pid for pid in here[title] if pid not in known or known[pid][1] > last_seen]
            if len(newer) == 1:
                out[old_id] = newer[0]
        return out

    def pub_title(self, pub_id):
        row = self.conn.execute("SELECT title FROM publications WHERE pub_id = ?", (pub_id,)).fetchone()
        return row[0] if row else None

    def openalex_works(self, pub_id):
        """(work_ids, matched_at date), or None if never matched."""
        row = self.conn.execute("SELECT work_ids, matched_at FROM openalex_works WHERE pub_id = ?",
                                (pub_id,)).fetchone()
        return (json.loads(row[0]), dt.date.fromisoformat(row[1])) if row else None

    def known_citers(self, pub_id):
        """Set of OpenAlex ids already seen citing pub_id, or None if never looked up."""
        ids = {r[0] for r in self.conn.execute(
            "SELECT work_id FROM citing_works WHERE pub_id = ?", (pub_id,))}
        return ids or None

    def pending_citers(self):
        """{pub_id: (pending count, since date)}"""
        return {pid: (n, dt.date.fromisoformat(d)) for pid, n, d in self.conn.execute(
            "SELECT pub_id, pending, since FROM citer_pending")}


def norm_title(title):
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _year(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

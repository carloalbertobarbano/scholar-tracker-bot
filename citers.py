"""Find which papers cite yours, via OpenAlex.

Google Scholar blocks its "Cited by" pages for scripts, so when Scholar reports
new citations for a paper we ask OpenAlex (free, no key) for that paper's
citing works and report the ones we haven't seen before.

OpenAlex can lag Scholar by a few days. When it shows fewer new citers than
Scholar's jump, the gap is remembered as "pending" and checked again on later
runs (for up to PENDING_DAYS days), so late arrivals still get reported.
"""
import datetime as dt
import difflib
import re
import time
from dataclasses import dataclass

import requests

API = "https://api.openalex.org"
USER_AGENT = "scholar-tracker-bot/1.0 (personal use)"
MATCH_RATIO = 0.9        # title similarity needed to treat an OpenAlex work as the same paper
REMATCH_DAYS = 7         # retry papers OpenAlex didn't have after this long
PENDING_DAYS = 30        # keep looking for unidentified citers this long
BASELINE_DAYS = 30       # first lookup: only citers OpenAlex added this recently can be "new"
CITER_FIELDS = "id,doi,display_name,publication_year,created_date,authorships,primary_location"


@dataclass
class Citer:
    work_id: str
    title: str
    authors: list
    venue: str
    year: int
    url: str


class OpenAlex:
    def __init__(self, api_key=None, timeout=30):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.api_key = api_key
        self.timeout = timeout

    def get(self, path, **params):
        if self.api_key:
            params["api_key"] = self.api_key
        for attempt in range(4):
            r = self.session.get(f"{API}{path}", params=params, timeout=self.timeout)
            if r.status_code == 429 or r.status_code >= 500:
                wait = 10
                try:
                    wait = float(r.json().get("retryAfter", wait))
                except ValueError:
                    pass
                time.sleep(min(wait, 60) * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def match(self, title, surname):
        """OpenAlex ids of works that are this paper (Scholar merges versions, OpenAlex may not)."""
        query = " ".join(_norm(title).split()[:30])
        data = self.get("/works", filter=f"title.search:{query}", per_page=25,
                        select="id,display_name,authorships")
        ids = []
        for w in data.get("results", []):
            if difflib.SequenceMatcher(None, _norm(title), _norm(w.get("display_name"))).ratio() < MATCH_RATIO:
                continue
            names = " ".join(_norm(a.get("raw_author_name") or a.get("author", {}).get("display_name"))
                             for a in w.get("authorships", []))
            if surname and surname not in names.split():
                continue
            ids.append(_short_id(w["id"]))
        return ids

    def citing(self, work_ids):
        """Every work citing any of work_ids, as raw OpenAlex records."""
        out, page = {}, 1
        while True:   # page= rather than cursor=, which needs an API key
            data = self.get("/works", filter="cites:" + "|".join(work_ids), per_page=200,
                            page=page, select=CITER_FIELDS)
            results = data.get("results", [])
            for w in results:
                out[_short_id(w["id"])] = w
            if len(results) < 200 or page * 200 >= data.get("meta", {}).get("count", 0):
                break
            page += 1
        return out


def find_new(history, deltas, surname, today, api_key=None, log=print):
    """Look up citers for papers that gained citations (deltas) or still have pending ones.

    Returns {pub_id: {'citers': [Citer], 'missing': int}}, where missing is how many
    of Scholar's new citations OpenAlex can't show yet. Never raises: on errors the
    paper stays pending and is retried next run.
    """
    client = OpenAlex(api_key)
    targets, since = {pid: d for pid, d in deltas.items() if d > 0}, {}
    for pid, (pending, first) in history.pending_citers().items():
        if pending > 0 and (today - first).days <= PENDING_DAYS:
            targets[pid] = targets.get(pid, 0) + pending
            since[pid] = first

    found = {}
    for pid, expected in targets.items():
        new = []
        try:
            works = _works_for(client, history, pid, surname, today)
            if works:
                citing = client.citing(works)
                known = history.known_citers(pid)
                if known is None:   # first lookup: everything is old except very recent additions
                    cutoff = (today - dt.timedelta(days=BASELINE_DAYS)).isoformat()
                    recent = sorted((w for w in citing.values() if (w.get("created_date") or "") >= cutoff),
                                    key=lambda w: w.get("created_date") or "", reverse=True)
                    new = [_citer(w) for w in recent[:expected]]
                else:
                    new = [_citer(w) for wid, w in citing.items() if wid not in known]
                history.add_citers(pid, [_citer(w) for w in citing.values()], today)
        except Exception as e:  # OpenAlex down or rate limited: try again next run
            log(f"OpenAlex lookup failed for {pid}: {type(e).__name__}: {e}")
        missing = max(0, expected - len(new))
        history.set_pending_citers(pid, missing, since.get(pid, today))
        if new or pid in deltas:
            found[pid] = {"citers": new, "missing": missing}
    return found


def _works_for(client, history, pid, surname, today):
    cached = history.openalex_works(pid)
    if cached is not None:
        ids, matched_at = cached
        if ids or (today - matched_at).days < REMATCH_DAYS:
            return ids
    title = history.pub_title(pid)
    ids = client.match(title, surname) if title else []
    history.set_openalex_works(pid, ids, today)
    return ids


def _citer(w):
    loc = w.get("primary_location") or {}
    source = loc.get("source") or {}
    url = w.get("doi") or loc.get("landing_page_url") or w["id"]
    authors = [a.get("author", {}).get("display_name") or a.get("raw_author_name")
               for a in w.get("authorships", [])]
    return Citer(work_id=_short_id(w["id"]), title=" ".join((w.get("display_name") or "").split()),
                 authors=[a for a in authors if a], venue=source.get("display_name") or "",
                 year=w.get("publication_year"), url=url)


def _short_id(url):
    return url.rsplit("/", 1)[-1]


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def surname_of(name):
    words = _norm(name).split()
    return words[-1] if words else None

"""Telegram message text (HTML parse mode).

Written to be skimmed on a phone: short lines, one idea per line, the key
number in bold, details tucked into an expandable quote.
"""
from html import escape

ARROWS = {"up": "↗", "flat": "→", "down": "↘", None: ""}
TREND_WORD = {"up": "accelerating", "flat": "steady", "down": "slowing", None: None}
TELEGRAM_LIMIT = 4096
TOP_MOVERS = 5
LIST_MAX = 15
CITERS_MAX = 5          # citing papers listed per paper in the daily message


def _short(text, n):
    t = " ".join(text.split())
    return t if len(t) <= n else t[: n - 1].rstrip(" ,:;-") + "…"


def _title(p, n=70):
    return escape(_short(p.title, n), quote=False)


def _signed(n):
    return f"+{n}" if n > 0 else f"−{abs(n)}" if n < 0 else "0"


def _year_end(report):
    a = report.author
    return (f"about <b>{a.total_year_end:,.0f}</b> "
            f"<i>(likely {a.citedby + a.lo:,.0f}–{a.citedby + a.hi:,.0f})</i>")


def _citer_lines(found, limit=CITERS_MAX):
    """Lines listing the papers citing one of ours. found: {'citers': [Citer], 'missing': int}."""
    lines = []
    citers = found.get("citers", []) if found else []
    for c in citers[:limit]:
        title = escape(_short(c.title, 80), quote=False)
        title = f'<a href="{escape(c.url)}">{title}</a>' if c.url else title
        who = c.authors[0].split()[-1] if c.authors else ""
        who += " et al." if len(c.authors) > 1 else ""
        where = " ".join(str(x) for x in (c.venue, c.year) if x)
        meta = " · ".join(escape(x, quote=False) for x in (who, where) if x)
        lines.append(f"   └ {title}" + (f" <i>({meta})</i>" if meta else ""))
    if len(citers) > limit:
        lines.append(f"   └ <i>…and {len(citers) - limit} more</i>")
    if found and found.get("missing"):
        n = found["missing"]
        lines.append(f"   └ <i>{n} not identified yet, I'll keep checking</i>")
    return lines


def daily(report, new_pubs, changed, citers=None):
    """new_pubs: [PaperForecast]; changed: [(PaperForecast, delta)];
    citers: {pub_id: {'citers': [Citer], 'missing': int}} from citers.find_new.
    None when nothing happened."""
    citers = citers or {}
    changed_ids = {p.pub_id for p, _ in changed}
    by_id = {p.pub_id: p for p in report.papers}
    late = [(by_id[pid], f) for pid, f in citers.items()
            if pid not in changed_ids and pid in by_id and f.get("citers")]
    if not new_pubs and not changed and not late:
        return None
    a = report.author
    net = sum(d for _, d in changed)
    lines = []
    if changed:
        noun = "citation" if abs(net) == 1 else "citations"
        lines.append(f"🔔 <b>{_signed(net)} new {noun}</b>" if net > 0
                     else "🔔 <b>Citation update</b>")
        lines.append(f"Total now <b>{a.citedby:,}</b> · heading for ~{a.total_year_end:,.0f} by Dec 31")
        lines.append("")
        for p, d in sorted(changed, key=lambda t: t[1], reverse=True):
            lines.append(f"<b>{_signed(d)}</b>  {_title(p)}")
            if d > 0:
                lines += _citer_lines(citers.get(p.pub_id))
    if late:
        if lines:
            lines.append("")
        lines.append("📄 <b>More citing papers found</b>")
        for p, f in late:
            lines.append(_title(p))
            lines += _citer_lines(f)
    if new_pubs:
        if lines:
            lines.append("")
        lines.append("🆕 <b>New on your profile</b>")
        for p in new_pubs:
            year = f" · {p.year}" if p.year else ""
            lines.append(f"{_title(p)}{year}")
    return "\n".join(lines)


def summary(report, title="Weekly citation report", note=None):
    a = report.author
    head = [
        f"📊 <b>{escape(title, quote=False)}</b>",
        f"<i>{report.today:%A, %d %B %Y}</i>",
        "",
        *([f"⚠️ {escape(note, quote=False)}", ""] if note else []),
        f"<b>{a.citedby:,}</b> citations · h-index <b>{a.hindex}</b> · i10 <b>{a.i10index}</b>",
        "",
    ]
    if a.fit:
        trend = TREND_WORD[a.fit.trend]
        head.append(f"📈 <b>Pace:</b> {a.fit.rate:,.0f} a year" + (f", {trend}" if trend else ""))
    head.append(f"🎯 <b>By Dec 31:</b> {_year_end(report)}")
    if a.year_count is not None:
        src = " <i>(Google Scholar)</i>" if a.year_count_source == "scholar" else ""
        head.append(f"🗓 <b>{report.today.year} so far:</b> {a.year_count:,} citations{src}")

    movers = sorted((p for p in report.papers if p.expected_gain >= 0.5),
                    key=lambda p: p.expected_gain, reverse=True)[:TOP_MOVERS]
    body = []
    if movers:
        body += ["", "🔥 <b>Top movers</b>"]
        for i, p in enumerate(movers, 1):
            details = [f"{p.citations:,} → ~{p.year_end:,.0f} by Dec 31"]
            if p.recent_gain:
                details.append(f"+{p.recent_gain} in the last {p.recent_days} days")
            if p.trend in ("up", "down"):
                details.append(f"{TREND_WORD[p.trend]} {ARROWS[p.trend]}")
            body += ["", f"<b>{i}. {_title(p)}</b>", " · ".join(details)]

    foot = ["", "<i>“Likely” is an 80% range. Trends firm up after a few weeks of daily checks.</i>"]

    # All papers by pace, folded away; trimmed so the message fits one Telegram message.
    ranked = [p for p in report.papers if p.fit and p.citations > 0 and p.rate >= 0.5]
    rows = [f"<b>{p.rate:.0f}</b>/yr{(' ' + ARROWS[p.trend]) if p.trend else ''} · {_title(p, 60)}"
            for p in ranked[:LIST_MAX]]
    if len(ranked) > LIST_MAX:
        rows.append(f"<i>…and {len(ranked) - LIST_MAX} more</i>")
    fixed = "\n".join(head + body + foot)
    while rows:
        quote = ("\n\n<blockquote expandable>📚 <b>All papers by pace</b>\n"
                 + "\n".join(rows) + "</blockquote>")
        if len(fixed) + len(quote) <= TELEGRAM_LIMIT:
            break
        rows.pop()
    quote = quote if rows else ""
    return "\n".join(head + body) + quote + "\n" + "\n".join(foot)


def split(text, limit=TELEGRAM_LIMIT):
    """Split on line boundaries to respect Telegram's message size limit."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks

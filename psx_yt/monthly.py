"""A calendar month on the tracked channels, compared with the month before: activity, the stocks and sectors they
talked about (with each stock's price move), what was new or went quiet, explicit calls, and the market backdrop.

Same shape as the daily digest ({"title", "headline", "sections"}), so the dashboard, Markdown and Telegram output
all reuse the digest's renderers.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from . import db, prices, track
from .tickers import Stock

TOP = 8  # stocks per list
QUIET_MONTHS = 3  # "new" means not discussed in this many months before


def _shift(month: str, n: int) -> str:
    y, m = map(int, month.split("-"))
    m += n
    y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
    return f"{y:04d}-{m:02d}"


def last_complete(today: date | None = None) -> str:
    """The calendar month before `today`'s, as 'YYYY-MM'."""
    today = today or datetime.now(timezone.utc).date()
    return _shift(today.strftime("%Y-%m"), -1)


def available(conn, today: date | None = None, n: int = 6) -> list[str]:
    """Up to `n` months with videos, newest first; the current month (to date) is included."""
    today = today or datetime.now(timezone.utc).date()
    rows = conn.execute("SELECT DISTINCT substr(published_at, 1, 7) FROM videos WHERE substr(published_at, 1, 7) <= ? "
                        "ORDER BY 1 DESC LIMIT ?", (today.strftime("%Y-%m"), n)).fetchall()
    return [r[0] for r in rows]


def _label(month: str) -> str:
    return datetime.strptime(month, "%Y-%m").strftime("%B %Y")


def _short(month: str) -> str:
    return datetime.strptime(month, "%Y-%m").strftime("%b")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _counts(conn, table: str, key: str, start: str, end: str) -> dict[str, dict]:
    """Per stock or sector: videos, bullish and bearish mentions in [start, end)."""
    out = defaultdict(lambda: {"videos": 0, "bull": 0, "bear": 0})
    for r in conn.execute(
            f"""SELECT m.{key} AS k, m.sentiment FROM {table} m JOIN videos v ON v.id = m.video_id
                WHERE substr(v.published_at, 1, 10) >= ? AND substr(v.published_at, 1, 10) < ?""", (start, end)):
        c = out[r["k"]]
        c["videos"] += 1
        c["bull"] += r["sentiment"] > 0
        c["bear"] += r["sentiment"] < 0
    return out


def _tone(c: dict) -> float:
    return (c["bull"] - c["bear"]) / c["videos"] if c["videos"] else 0.0


def _move(series, start: str, end: str):
    """% change from the last close before `start` to the last close before `end`, or None."""
    before = [c for d, c, _ in series if d < start]
    upto = [c for d, c, _ in series if d < end]
    if not before or len(upto) <= len(before):
        return None
    return 100 * (upto[-1] / before[-1] - 1)


def build(conn, stocks: dict[str, Stock], month: str | None = None, today: date | None = None) -> dict:
    """Report on calendar month `month` ('YYYY-MM'; default: last complete month) against the month before."""
    today = today or datetime.now(timezone.utc).date()
    month = month or last_complete(today)
    prev = _shift(month, -1)
    start, end, pstart = f"{month}-01", f"{_shift(month, 1)}-01", f"{prev}-01"
    to_date = end > today.isoformat()
    m_name, p_name = _short(month), _short(prev)
    pend = start  # the month before, compared in full, or over the same days when this month isn't over yet
    if to_date:
        days = today.day
        pend = min(date.fromisoformat(pstart) + timedelta(days=days), date.fromisoformat(start)).isoformat()
        p_name = f"1–{days} {p_name}"

    def videos(a, b):
        return conn.execute(
            """SELECT c.title AS channel, COUNT(*) AS n, COALESCE(SUM(v.views), 0) AS views FROM videos v
               LEFT JOIN channels c ON c.id = v.channel_id
               WHERE substr(v.published_at, 1, 10) >= ? AND substr(v.published_at, 1, 10) < ?
               GROUP BY v.channel_id ORDER BY n DESC, views DESC""", (a, b)).fetchall()

    now_ch, prev_ch = videos(start, end), videos(pstart, pend)
    n_now, n_prev = sum(r["n"] for r in now_ch), sum(r["n"] for r in prev_ch)
    views_now, views_prev = sum(r["views"] for r in now_ch), sum(r["views"] for r in prev_ch)
    prev_by = {r["channel"]: r["n"] for r in prev_ch}

    activity = []
    if n_now:
        activity.append(f"{_plural(n_now, 'video')} across {_plural(len(now_ch), 'channel')} ({n_prev} in {p_name}); "
                        f"{views_now:,} views ({views_prev:,} in {p_name})")
        activity.append("Most active: " + ", ".join(f"{r['channel']} ({r['n']})" for r in now_ch[:4]))
        most_viewed = sorted(now_ch, key=lambda r: -r["views"])[:2]
        activity.append("Most viewed: " + ", ".join(f"{r['channel']} ({r['views']:,} views)" for r in most_viewed))
        changes = sorted(((r["n"] - prev_by.get(r["channel"], 0), r["channel"], r["n"]) for r in now_ch),
                         key=lambda x: -abs(x[0]))
        moved = [f"{ch} {prev_by.get(ch, 0)}→{n}" for d, ch, n in changes if abs(d) >= 5][:4]
        if moved:
            activity.append("Biggest changes in output: " + ", ".join(moved))
    else:
        activity.append("No videos this month")

    st_now, st_prev = _counts(conn, "mentions", "symbol", start, end), _counts(conn, "mentions", "symbol", pstart, pend)
    series = {s: prices.load_series(conn, s) for s in st_now}
    discussed = []
    for sym, c in sorted(st_now.items(), key=lambda kv: (-kv[1]["videos"], kv[0]))[:TOP]:
        move = _move(series[sym], start, end) if series[sym] else None
        tone = _tone(c)
        bits = [f"{_plural(c['videos'], 'video')} ({st_prev[sym]['videos'] if sym in st_prev else 0} in {p_name})"]
        if abs(tone) >= 0.25:
            bits.append("bullish tone" if tone > 0 else "bearish tone")
        if move is not None:
            bits.append(f"price {move:+.1f}%")
        discussed.append(f"{sym}: " + ", ".join(bits))

    earlier = {r[0] for r in conn.execute(
        """SELECT DISTINCT m.symbol FROM mentions m JOIN videos v ON v.id = m.video_id
           WHERE substr(v.published_at, 1, 10) >= ? AND substr(v.published_at, 1, 10) < ?""",
        (f"{_shift(month, -QUIET_MONTHS)}-01", start))}
    changes = []
    new = sorted((s for s in st_now if s not in earlier), key=lambda s: (-st_now[s]["videos"], s))
    if new:
        changes.append(f"New (not discussed in the {QUIET_MONTHS} months before): " +
                       ", ".join(f"{s} ({st_now[s]['videos']})" for s in new[:TOP]))
    rising = sorted(((c["videos"] - st_prev[s]["videos"], s) for s, c in st_now.items()
                     if s in st_prev and c["videos"] >= 2 * st_prev[s]["videos"] and c["videos"] >= 4), reverse=True)
    if rising:
        changes.append("Buzz rising: " + ", ".join(f"{s} {st_prev[s]['videos']}→{st_now[s]['videos']}"
                                                   for _, s in rising[:TOP]))
    quiet = sorted((s for s, c in st_prev.items() if c["videos"] >= 2 and s not in st_now),
                   key=lambda s: (-st_prev[s]["videos"], s))
    if quiet:
        changes.append(f"Gone quiet (none in {m_name}): " + ", ".join(f"{s} ({st_prev[s]['videos']} in {p_name})"
                                                                     for s in quiet[:TOP]))

    se_now = _counts(conn, "sector_mentions", "sector", start, end)
    se_prev = _counts(conn, "sector_mentions", "sector", pstart, pend)
    sectors = []
    for sec, c in sorted(se_now.items(), key=lambda kv: (-kv[1]["videos"], kv[0]))[:6]:
        p = se_prev.get(sec, {"videos": 0, "bull": 0, "bear": 0})
        bits = [f"{_plural(c['videos'], 'video')} ({p['videos']} in {p_name})"]
        t_now, t_prev = _tone(c), _tone(p)
        if p["videos"] and abs(t_now - t_prev) >= 0.15:
            bits.append(f"tone {'improving' if t_now > t_prev else 'turning bearish'} ({t_prev:+.2f}→{t_now:+.2f})")
        elif abs(t_now) >= 0.25:
            bits.append(f"{'bullish' if t_now > 0 else 'bearish'} tone ({t_now:+.2f})")
        members = [s for s in st_now if stocks.get(s) and stocks[s].sector == sec and series.get(s)]
        moves = [m for m in (_move(series[s], start, end) for s in members) if m is not None]
        if moves:
            bits.append(f"its discussed stocks {sum(moves) / len(moves):+.1f}% on average")
        sectors.append(f"{sec}: " + ", ".join(bits))
    gone = [s for s, p in se_prev.items() if p["videos"] >= 4 and se_now.get(s, {"videos": 0})["videos"] <= p["videos"] / 2]
    if gone:
        sectors.append("Fading: " + ", ".join(f"{s} {se_prev[s]['videos']}→{se_now.get(s, {'videos': 0})['videos']}"
                                              for s in sorted(gone, key=lambda s: -se_prev[s]["videos"])[:4]))

    calls = [c for c in track.evaluate(conn) if start <= c["published"][:10] < end and c["call"] in ("buy", "sell")]
    call_lines = []
    for c in sorted(calls, key=lambda c: c["published"]):
        since = f", {c['now']:+.1f}% since" if c["now"] is not None else ""
        call_lines.append(f"{c['symbol']} {c['call']} ({c['channel']}, {c['published'][8:10]} {m_name}{since})")
    if not call_lines:
        call_lines = ["No explicit buy or sell calls detected in titles or descriptions"]
    elif len(call_lines) > TOP:
        call_lines = call_lines[:TOP] + [f"…and {len(call_lines) - TOP} more in the dashboard's call log"]

    # Market backdrop: equal-weight average of every priced stock, and the month's biggest movers among them.
    moves = {}
    for sym in prices.priced_symbols(conn):
        m = _move(series[sym] if sym in series else prices.load_series(conn, sym), start, end)
        if m is not None:
            moves[sym] = m
    market = []
    if moves:
        avg = sum(moves.values()) / len(moves)
        line = f"Average tracked stock {avg:+.1f}% ({_plural(len(moves), 'stock')})"
        pmoves = [m for m in (_move(prices.load_series(conn, s), pstart, pend) for s in moves) if m is not None]
        if pmoves:
            line += f"; {sum(pmoves) / len(pmoves):+.1f}% in {p_name}"
        market.append(line)
        ranked = sorted(moves.items(), key=lambda kv: kv[1])
        market.append("Best: " + ", ".join(f"{s} {m:+.1f}%" for s, m in ranked[::-1][:4]))
        market.append("Worst: " + ", ".join(f"{s} {m:+.1f}%" for s, m in ranked[:4]))

    title = f"PSX YouTube monthly report, {_label(month)}" + (f" (to {today.day} {m_name})" if to_date else "")
    headline = (f"{_plural(n_now, 'video')} ({n_prev} in {p_name}), {_plural(len(st_now), 'stock')} named "
                f"({len(st_prev)} in {p_name})")
    if st_now:
        top = max(st_now.items(), key=lambda kv: (kv[1]["videos"], kv[0]))
        headline += f"; most discussed: {top[0]} ({_plural(top[1]['videos'], 'video')})"
    cap = db.caption_stats(conn)
    if cap["waiting"]:
        headline += f". Captions read for {cap['read']} of {cap['total']} videos, so spoken calls are missed"
    sections = [{"title": "Activity", "items": activity},
                {"title": "Most discussed stocks", "items": discussed},
                {"title": "New, rising and gone quiet", "items": changes},
                {"title": "Sectors", "items": sectors},
                {"title": "Explicit calls", "items": call_lines},
                {"title": "Market (daily closes)", "items": market}]
    return {"title": title, "month": month, "date": today.isoformat(), "headline": headline,
            "sections": [s for s in sections if s["items"]]}

"""The race after each broadcast, period by period: for each player, what they made a round, how
often they bought first after an early broadcast, how long after the broadcast was made their
first buy answering it came, and about how many pages they keep open.

    uv run -m analysis.race_hourly rounds.pkl foob,fast_trades_jev,prrrrrrrrrrrrr 1
    uv run -m analysis.race_hourly older.pkl,newer.pkl foob,fast_trades_jev 2

FILES is one or more copies made by fetch_rounds.py, comma-separated; rounds in more than one are
counted once. The last argument is the length of a period in hours (default 1).

Early in a drop a broadcast goes out about every 0.6 s with a price that hasn't moved since the
last one, and whoever buys first after it gets that price (see the timing study in
docs/player-study.md). "Won" is the share of early broadcasts after which the player's buy was
the first of anyone's to answer it.

"Made to buy" is timed from when the broadcast was made, not from when it was written to the
player. timing.py's "answer" starts from the latest write to any of the player's pages, so for a
player with many pages open it starts near the end of the fan-out and looks a few ms quicker than
it is. Made to buy takes in both their place in the send order and their network and code, so
it is the time that decides the race, whatever their number of pages.

"Pages" is estimated from where the player's latest page came in each broadcast's random send
order. With n pages, the latest of n random places x has P(below x) = x^n, so n = -N / sum(ln x),
over buys taken after the broadcast had been written to every page (so that all their pages had
it). The server allows MAX_STREAMS_PER_ADDRESS (20) from one address.

From rules version 5 buys are cleared in batches, every share in a batch at one price, so the
first buy after a broadcast does no better than the rest of its batch, and "price" messages
come 0.1 s apart wherever there is trading, so early broadcasts can't be picked out by the gap
after them. For those rounds "won" and "made to buy" are left out ("-" for a period with none
before), and only what each player made a round and their pages are counted.
"""
import collections
import math
import pickle
import statistics as st
import sys

from analysis import reader

EARLY_GAP = 0.3  # seconds: a broadcast is "early" if the next comes at least this long after it

rows, names, ids = [], {}, set()
for path in sys.argv[1].split(","):
    d = pickle.load(open(path, "rb"))
    names.update(d["names"])
    rows += [r for r in d["rows"] if r.get("timing") and r["id"] not in ids]
    ids |= {r["id"] for r in rows}
rows.sort(key=lambda r: r["id"])
by_name = {v.lower(): k for k, v in names.items()}
watch = [(n, by_name[n.lower()]) for n in sys.argv[2].split(",") if n.lower() in by_name]
HOURS = int(sys.argv[3]) if len(sys.argv) > 3 else 1


def period(r):
    hour = int(r["started_at"][11:13])
    return f"{r['started_at'][5:10]} {hour // HOURS * HOURS:02d}h"


def q(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(p * len(values)))] if values else float("nan")


per = collections.defaultdict(list)
for r in rows:
    per[period(r)].append(r)
print(f"{len(rows)} rounds with timing, {rows[0]['started_at'][:16]} .. {rows[-1]['started_at'][:16]} UTC")
print("Each cell: made a round | won | made to buy, fastest tenth / median, ms | pages")
batched = sum(reader.rules(r) >= 5 for r in rows)
if batched:
    print(f"{batched} rounds were cleared in batches (rules 5): won and made to buy leave them out")
print(f"{'period':>10} {'rounds':>6} {'commit':>8} " + " ".join(f"{n[:30]:>34}" for n, k in watch))
for p in sorted(per):
    rs = per[p]
    made = collections.defaultdict(list)
    wins, profit = collections.Counter(), collections.Counter()
    log_place, n_place = collections.Counter(), collections.Counter()
    n_broadcasts = 0
    for r in rs:
        b = r["timing"]["broadcasts"]
        early = {i for i in range(len(b) - 1) if b[i + 1][0] - b[i][0] >= EARLY_GAP} if reader.rules(r) < 5 else set()
        firsts = {}
        for (f, s, k, side, price, pts), (taken, seen, idx) in zip(r["buys"], r["timing"]["buys"]):
            profit[k] += (side == r["bucket"]) - price
            if idx is not None:
                first, last = b[idx][1], b[idx][2]
                if first is not None and last is not None and last - first > 0.005 and taken >= last:
                    x = (seen - first) / (last - first)
                    if 0 < x < 1:
                        log_place[k] += math.log(x)
                        n_place[k] += 1
            if idx in early:
                firsts.setdefault(idx, {}).setdefault(k, taken - b[idx][0])
        for idx, by_player in firsts.items():
            n_broadcasts += 1
            wins[min(by_player, key=by_player.get)] += 1
            for k, t in by_player.items():
                made[k].append(t * 1000)
    commit = collections.Counter((r.get("commit_id") or "")[:7] for r in rs).most_common(1)[0][0]
    cells = []
    for n, k in watch:
        pages = -n_place[k] / log_place[k] if n_place[k] >= 50 and log_place[k] < 0 else float("nan")
        won = f"{100 * wins[k] / n_broadcasts:3.0f}%" if n_broadcasts else "   -"
        speed = f"{q(made[k], .1):5.1f}/{q(made[k], .5):5.1f}" if n_broadcasts else "    -/    -"
        cells.append(f"{profit[k] / len(rs):+5.1f} | {won} | {speed} | {pages:4.1f}")
    print(f"{p:>10} {len(rs):6d} {commit:>8} " + " ".join(f"{c:>34}" for c in cells))

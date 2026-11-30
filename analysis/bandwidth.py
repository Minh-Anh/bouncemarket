"""What the game sends one page, and how much a lower limit on pages per address would save.

    uv run -m analysis.bandwidth rounds.pkl [SINCE]

SINCE is a time such as 2026-11-29T15:20 (default: every round in the file). The bytes are the
messages' text only, rebuilt from each round's path and broadcasts the way broadcast.py writes
them: TLS, TCP and HTTP framing come on top. Per round, a page is sent every "game" broadcast of
the drop (the positions go out once each), the once-a-second messages of the countdown, the
leaderboard and its own "me". From rules version 5 it is also sent a "price" message at the end
of every batch that moved the price when no "game" message was due: the log doesn't say which
broadcasts those were, so reader.message_kinds() works it out from the sending rules.

Pages per player are estimated as in race_hourly.py, for players who bought often enough. Pages
that never buy can't be seen in the round log, so the pages a cap would cut are a floor. The
server's own log line (limits.log_streams(): "Most from one address: ...") gives the real
counts for the busiest addresses.
"""
import collections
import json
import math
import pickle
import statistics as st
import sys

from analysis import reader
from bouncemarket import config, streams
from bouncemarket.broadcast import rounded

d = pickle.load(open(sys.argv[1], "rb"))
names = d["names"]
since = sys.argv[2] if len(sys.argv) > 2 else ""
rows = [r for r in d["rows"] if r.get("timing") and r["started_at"] >= since]
name = lambda k: names.get(k, f"(guest {k})")


def game_message(dropping=True):
    """The length of a "game" message with typical values and no positions."""
    m = {"dropping": dropping, "seconds_to_drop": 0 if dropping else 3.4172881603240967, "prices": {"left": 0.53, "right": 0.47},
         "costs": {"left": 0.54, "right": 0.48}, "betting_open": True, "online": 271, "last_bucket": "left"}
    if dropping:
        m.update(frame=123, first_position=160, positions=[])
    return len(streams.sse("game", m).encode())


price_message = len(streams.sse("price", [120, 0.53, 0.54, 0.48]).encode())
row = {"rank": 3, "name": "prrrrrrrrrrrrr", "points": 12345.67}
leaderboard = len(streams.sse("leaderboard", {"top": [row] * 10, "around_me": [row] * 5, "hour": [row] * 10}).encode())
me = len(streams.sse("me", {"id": "x" * 36, "name": "someone", "points": 123.45, "shares": {"left": 3, "right": 0},
                            "spent": 0, "last_won": 1.2, "name_locked": False}).encode())
per_round, seconds, prices = [], [], []
for r in rows:
    positions = sum(len(json.dumps(rounded(p), separators=(",", ":"))) + 1 for p in r["path"])
    kinds = reader.message_kinds(r)
    prices.append(kinds.count("price"))
    drop = kinds.count("game") * game_message() + prices[-1] * price_message + positions
    between = (config.COUNTDOWN_SECONDS + 2) * game_message(dropping=False)
    per_round.append(drop + between + leaderboard + me)
    seconds.append(len(r["path"]) / 60 + config.COUNTDOWN_SECONDS)
hours = sum(seconds) / 3600
per_hour = st.mean(per_round) * len(rows) / hours  # bytes an hour to one page
pages = st.median(queued for r in rows for *_, queued, written in r["timing"]["broadcasts"])
print(f"{len(rows)} rounds, {rows[0]['started_at'][:16]} .. {rows[-1]['started_at'][:16]} UTC, {len(rows) / hours:.0f} rounds an hour, "
      f"{st.mean(len(r['timing']['broadcasts']) for r in rows):.0f} broadcasts a drop")
if any(prices):
    print(f"  of them {st.mean(prices):.0f} \"price\" messages of {price_message} B (rules 5), worked out from the sending rules")
print(f"One page: {st.mean(per_round) / 1000:.1f} kB a round (leaderboard {leaderboard} B, me {me} B), "
      f"{per_hour / 1e6:.1f} MB an hour, {per_hour * 24 * 30 / 1e9:.1f} GB in 30 days")
print(f"All {pages:.0f} pages (median): {pages * per_hour / 1e9:.2f} GB an hour, {pages * per_hour * 24 * 30 / 1e12:.2f} TB in 30 days")

log_place, n_place = collections.Counter(), collections.Counter()
for r in rows:
    b = r["timing"]["broadcasts"]
    for (f, s, k, *_), (taken, seen, idx) in zip(r["buys"], r["timing"]["buys"]):
        if idx is None:
            continue
        first, last = b[idx][1], b[idx][2]
        if not first or not last or last - first < 0.005 or taken < last:
            continue
        x = (seen - first) / (last - first)
        if 0 < x < 1:
            log_place[k] += math.log(x)
            n_place[k] += 1
estimate = {k: -n_place[k] / log_place[k] for k in n_place if n_place[k] >= 100 and log_place[k] < 0}
many = sorted(((v, k) for k, v in estimate.items() if v >= 3), reverse=True)
print(f"\n{len(estimate)} players with 100+ buys to go by. Those with 3 or more pages open (estimated):")
print("  " + ", ".join(f"{name(k)} {v:.0f}" for v, k in many))
for cap in (5, 10):
    cut = sum(max(0, v - cap) for v, k in many)
    print(f"A limit of {cap} from one address: at least {cut:.0f} of {pages:.0f} pages fewer ({cut / pages:.0%}), "
          f"{cut * per_hour / 1e9:.2f} GB an hour, {cut * per_hour * 24 * 30 / 1e12:.2f} TB in 30 days")

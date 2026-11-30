"""How fast does a player's edge decay with reaction time?

For each buy at frame f (arrival index i), the same buy made d frames later would have been
charged costs_for_net(net) for the same side, where net counts every buy (players and the
counterparty) that arrived at frames < f + d, minus this player's own buys from index i on
(so their own buying isn't counted as moving the price against them). Buys whose f + d is at or
past close_frame couldn't have been made: they're left out of every column, so each column
compares the same buys. Also: how much of the edge is gone within each delay.

From rules version 5 the buys are cleared in batches (pricing.BATCH_FRAMES frames), so the
buy made d frames later joins the batch of frame f + d, and is charged that batch's price worked
out again with it in it (pricing.batch_costs()): the net before that batch, and that batch's
shares on each side, both without this player's own buys from index i on, as above, and then
this share added. Everyone else's buys, the counterparty's included, stay where they were. A
delay that stays inside the buy's own batch changes nothing but the player's own buys.

    uv run -m analysis.delay rounds.pkl foob,martin
"""
import bisect
import collections
import pickle
import sys

from analysis import reader
from bouncemarket.game import pricing

d = pickle.load(open(sys.argv[1], "rb"))
rows, names = d["rows"], d["names"]
by = {v.lower(): k for k, v in names.items()}
targets = sys.argv[2].split(",")
DELAYS = [0, 1, 2, 3, 4, 6, 9, 12, 18, 30, 60]
groups = {t: {by[t.lower()]} for t in targets if t.lower() in by}
everyone = {b[2] for r in rows for b in r["buys"]}
groups["everyone else"] = everyone - set().union(*groups.values())
sign = lambda side: 1 if side == "left" else -1

for g, keys in groups.items():
    profit = collections.Counter(); n = 0
    for r in rows:
        close, win = r["close_frame"], r["bucket"]
        # all buys in arrival order with counterparty buys placed before player buys of the same frame
        events = sorted([(f, 0, j, s, None) for j, (f, s) in enumerate(r["bot_buys"])] +
                        [(b[0], 1, j, b[3], b[2]) for j, b in enumerate(r["buys"])], key=lambda e: (e[0], e[1], e[2]))
        frames = [e[0] for e in events]
        cum = [0]
        for e in events:
            cum.append(cum[-1] + sign(e[3]))
        own = [(j, b[0], sign(b[3])) for j, b in enumerate(r["buys"]) if b[2] in keys]
        if not own:
            continue
        own_frames = [o[1] for o in own]
        own_cum = [0]
        for o in own:
            own_cum.append(own_cum[-1] + o[2])
        batched = reader.rules(r) >= 5
        if batched:
            # The shares bought in each batch, every buy's batch, and the player's own buys by batch.
            counts = collections.defaultdict(lambda: {"left": 0, "right": 0})
            for e in events:
                counts[pricing.batch_of(e[0])][e[3]] += 1
            event_batches = [pricing.batch_of(e[0]) for e in events]  # in order, as events are in frame order
            own_batches = [pricing.batch_of(o[1]) for o in own]
            own_left = [0]
            for o in own:
                own_left.append(own_left[-1] + (o[2] > 0))
        for idx, (j, f, sg) in enumerate(own):
            if f + DELAYS[-1] >= close:
                continue
            b = r["buys"][j]
            side, price = b[3], b[4]
            won = side == win
            n += 1
            for dly in DELAYS:
                if dly == 0:
                    cost = price
                elif batched:
                    batch = pricing.batch_of(f + dly)
                    # the player's own buys from this one on: those in earlier batches, then in this one
                    a = max(idx, bisect.bisect_left(own_batches, batch))
                    c = max(a, bisect.bisect_right(own_batches, batch))
                    net = cum[bisect.bisect_left(event_batches, batch)] - (own_cum[a] - own_cum[idx])
                    shares = dict(counts[batch])
                    shares["left"] -= own_left[c] - own_left[a]
                    shares["right"] -= (c - a) - (own_left[c] - own_left[a])
                    shares[side] += 1
                    cost = pricing.batch_costs(net, shares["left"], shares["right"])[side]
                else:
                    net_all = cum[bisect.bisect_left(frames, f + dly)]
                    mine_after = own_cum[bisect.bisect_left(own_frames, f + dly)] - own_cum[idx]
                    cost = reader.costs_for_net(r.get("rules", 3), net_all - mine_after)[side]
                profit[dly] += won - cost
    if not n:
        continue
    base = profit[0]
    cells = "  ".join(f"{dly:>2}f:{profit[dly] / n:+.4f}" for dly in DELAYS)
    keep = "  ".join(f"{dly:>2}f:{100 * profit[dly] / base:4.0f}%" for dly in DELAYS[1:]) if base > 0 else ""
    print(f"{g:>16} n={n:6d}  per buy  {cells}")
    if keep:
        print(f"{'':>16}          edge kept {keep}")

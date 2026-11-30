"""How long the server takes to send each broadcast, by hour and by the commit that played the
round: how many pages it was queued for, how long from it being made to the first page being
written, and from the first page to the last (the fan-out).

    uv run -m analysis.fanout rounds.pkl

A slower fan-out hurts a player with one page more than one with many: a player with n pages is
written about 1/(n+1) of the way through the fan-out, on average.

From rules version 5 the broadcasts include the small "price" messages, sent at the end of any
batch that moved the price, so a busy drop has several times as many, each a few dozen bytes.
"""
import collections
import pickle
import statistics as st
import sys

d = pickle.load(open(sys.argv[1], "rb"))


def q(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(p * len(values)))] if values else float("nan")


groups = collections.defaultdict(lambda: ([], [], []))
for r in d["rows"]:
    if not r.get("timing"):
        continue
    spread, lag, pages = groups[(r["started_at"][5:13], (r.get("commit_id") or "")[:7])]
    for built, first, last, queued, written in r["timing"]["broadcasts"]:
        if first is None or last is None:
            continue
        spread.append((last - first) * 1000)
        lag.append((first - built) * 1000)
        pages.append(queued)
print(f"{'hour':>9} {'commit':>8} {'pages':>5} {'fan-out p50':>11} {'p90':>5} {'p99':>5} {'made to first p50':>17} {'p99':>4}  (ms)")
for (hour, commit), (spread, lag, pages) in sorted(groups.items()):
    print(f"{hour:>9} {commit:>8} {st.median(pages):5.0f} {st.median(spread):11.1f} {q(spread, .9):5.1f} {q(spread, .99):5.1f} "
          f"{st.median(lag):17.2f} {q(lag, .99):4.1f}")

"""Break the market maker's P&L over the last hour into its parts, round by round.

For every round, with D = how many more shares (players + counterparty) the winning side has
than the losing side at the end, and b = PRICE_SOFTNESS, this is an exact identity:

  MM P&L vs players = lmsr        b*ln(1 + e^(-D/b)) - b*ln 2   (the LMSR's built-in subsidy)
                    + bot         counterparty shares' winnings - their exact cost (bots don't pay or collect)
                    + rounding    sum over player buys of (charged - exact LMSR cost), incl. the 0.01/0.99 clamp

From rules version 5 the buys are cleared in batches, and a share's exact cost is its batch's
exact (unrounded) price for its side (see pricing.batch_costs()): with buys on both sides, the
smaller side's shares pay their side's chance as it stood before the batch, and the bigger
side's share the rest, the LMSR's cost of the batch's net move with it. A batch's exact costs
add up to what its shares would have cost bought one after another, so the identity holds as
before.

    uv run --env-file .env -m analysis.market_maker [2026-11-27T21:59Z]
"""
import collections
import datetime
import math
import sys

from analysis import reader
from bouncemarket import packing
from bouncemarket.game import pricing

B = pricing.PRICE_SOFTNESS
STEP = math.exp(1 / B)


def exact_cost(net, side):
    left = 1 / (1 + math.exp(-net / B))
    p = left if side == "left" else 1 - left
    return B * math.log(1 - p + p * STEP)


def exact_batch_costs(net, left, right):
    """The exact price of a share on each side of a batch, before rounding and limits (see
    pricing.batch_costs()), when the left was net shares ahead before it: with as many on each
    side, the chance as it stood; otherwise the smaller side pays its chance as it stood, and the
    bigger side the rest of the batch's exact cost, the LMSR's cost of the net move included,
    shared among its shares."""
    chance = 1 / (1 + math.exp(-net / B))
    if left == right:
        return {"left": chance, "right": 1 - chance}
    big, small = ("left", "right") if left > right else ("right", "left")
    chance_big = chance if big == "left" else 1 - chance
    net_big = net if big == "left" else -net
    ahead = lambda n: B * (max(n / B, 0) + math.log1p(math.exp(-abs(n / B))))  # B * ln(1 + e^(n/B)), the LMSR's cost to have a side n ahead
    move = abs(left - right)
    move_cost = ahead(net_big + move) - ahead(net_big)
    paired = min(left, right)
    return {big: (paired * chance_big + move_cost) / max(left, right), small: 1 - chance_big}


def exact_costs(row):
    """The exact LMSR cost of every buy in a round: the players' in order, and the counterparty's in order."""
    if reader.rules(row) >= 5:
        costs = {batch["batch"]: exact_batch_costs(batch["net"], batch["left"], batch["right"]) for batch in reader.batches(row)}
        return [costs[pricing.batch_of(b[0])][b[3]] for b in row["buys"]], [costs[pricing.batch_of(f)][side] for f, side in row["bot_buys"]]
    # Merge: at the same frame, the counterparty's buys come before the players' (costs(frame) counted bot buys <= frame).
    events = [(f, 0, side) for f, side in row["bot_buys"]] + [(b[0], 1, b[3]) for b in row["buys"]]
    events.sort(key=lambda e: (e[0], e[1]))
    net = 0
    players, bots = [], []
    for f, is_player, side in events:
        (players if is_player else bots).append(exact_cost(net, side))
        net += 1 if side == "left" else -1
    return players, bots


def fetch(db, since):
    """The rounds played since a time, with their path, buys and counterparty buys unpacked."""
    rows = []
    params = {"select": "*", "order": "id", "started_at": f"gte.{since}", "limit": 40}
    while True:
        r = db.get("/rounds", params=params)
        r.raise_for_status()
        page = r.json()
        rows += page
        if len(page) < params["limit"]:
            break
        params["id"] = f"gt.{page[-1]['id']}"
    for row in rows:
        row["path"] = packing.unpack_path(reader.from_bytea(row["path"]))
        row["buys"] = packing.unpack_buys(reader.from_bytea(row["buys"]))
        row["bot_buys"] = reader.bot_buys(row)
    return rows


def study(rows, since):
    """Print the breakdown for these rounds (with "bot_buys", as fetch() or reader.unpack() leave them)."""
    tot = collections.Counter()
    mismatched_prices = 0
    by_depth = collections.defaultdict(lambda: [0, 0.0])  # buy frame as a fraction of close_frame -> [buys, player profit]
    by_price = collections.defaultdict(lambda: [0, 0.0])
    lmsr_terms, mm_round = [], []
    check_worst = 0.0
    commits = collections.Counter()
    batched = 0
    for row in rows:
        commits[row["commit_id"][:7]] += 1
        version = reader.rules(row)
        if version < 3:
            continue
        batched += version >= 5
        win = row["bucket"]
        players_exact, bots_exact = exact_costs(row)
        paid = payout = rounding = 0.0
        for (f, seen, key, side, price, points), ex, expected in zip(row["buys"], players_exact, reader.charged(row)):
            if abs(expected - price) > 1e-9:
                mismatched_prices += 1
            paid += price
            won = side == win
            payout += won
            rounding += price - ex
            frac = min(9, int(10 * f / max(1, row["close_frame"])))
            by_depth[frac][0] += 1
            by_depth[frac][1] += won - price
            band = "1.00" if price >= 1 else "0.99" if price >= 0.99 else "0.01 (floor)" if price <= 0.01 else f"{int(price * 10) / 10:.1f}-{int(price * 10) / 10 + 0.1:.1f}"
            by_price[band][0] += 1
            by_price[band][1] += won - price
        bot_cost = sum(bots_exact)
        bot_win = sum(side == win for f, side in row["bot_buys"])
        net = sum(1 if side == "left" else -1 for side in [*(side for f, side in row["bot_buys"]), *(b[3] for b in row["buys"])])
        D = net if win == "left" else -net
        lmsr = B * math.log(1 + math.exp(-D / B)) - B * math.log(2)
        bot = bot_win - bot_cost
        mm = paid - payout
        check_worst = max(check_worst, abs(mm - (lmsr + bot + rounding)))
        tot.update(rounds=1, paid=paid, payout=payout, mm=mm, lmsr=lmsr, bot=bot, rounding=rounding, n=len(row["buys"]))
        lmsr_terms.append(lmsr)
        mm_round.append(mm)

    n = tot["rounds"]
    print(f"rounds in the last hour: {len(rows)} (since {since[:19]}Z), commits {dict(commits)}; analysed {n} (rules 3 and later)")
    if batched:
        print(f"  of which {batched} cleared in batches (rules 5 and later)")
    print(f"player buys {tot['n']:.0f}; logged prices not matching the rebuilt market: {mismatched_prices}")
    print(f"identity check, worst |mm - parts| in a round: {check_worst:.6f}")
    print(f"players paid {tot['paid']:.2f}, paid out {tot['payout']:.2f}")
    print(f"MM net vs players: {tot['mm']:+.2f}  ({tot['mm'] / n:+.3f}/round)")
    print(f"  lmsr subsidy:   {tot['lmsr']:+.2f}  ({tot['lmsr'] / n:+.3f}/round; max possible {-B * math.log(2):.3f})")
    print(f"  bot shares:     {tot['bot']:+.2f}  ({tot['bot'] / n:+.3f}/round)")
    print(f"  rounding/clamp: {tot['rounding']:+.2f}  ({tot['rounding'] / n:+.3f}/round)")
    print(f"rounds where MM lost: {sum(m < 0 for m in mm_round)}/{n}; lmsr term within 0.1 of max in {sum(t < -B * math.log(2) + 0.1 for t in lmsr_terms)}/{n}")
    print("player profit by when in the betting window:")
    for k in sorted(by_depth):
        c, p = by_depth[k]
        print(f"  {k * 10:3d}-{k * 10 + 10:3d}%: {c:7d} buys, profit {p:+9.2f}, per buy {p / c:+.4f}")
    print("player profit by price paid:")
    for k in sorted(by_price):
        c, p = by_price[k]
        print(f"  {k:>12}: {c:7d} buys, profit {p:+9.2f}, per buy {p / c:+.4f}")
    return check_worst, mismatched_prices


if __name__ == "__main__":
    # The last hour, or from a time given as the first argument (e.g. 2026-11-27T21:59Z), to study one version's rounds.
    since = sys.argv[1] if len(sys.argv) > 1 else (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
    study(fetch(reader.connect(), since), since)

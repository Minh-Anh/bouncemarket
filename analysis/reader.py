"""Reads the round log back out of the database, for analysis (see docs/round-log.md).

    from analysis import reader
    for entry in reader.rounds():
        ...  # entry["path"], entry["states"], entry["buys"], entry["bucket"], ...

Only where the ball dropped from, and the seed of its hidden nudges, are needed to know its
state at every frame: the round is played again here from those, by the same simulate_drop()
the server uses, and checked against the path the server saved. Rounds played by older rules
are read by those rules, which are kept here.
"""
import bisect

import httpx

from bouncemarket import config, packing
from bouncemarket.game import RULES_VERSION, board, counterparty, physics, pricing

SIGN = {"left": 1, "right": -1}
ROUNDS_PER_REQUEST = 50  # a busy round is tens of kilobytes, so they are fetched a few at a time


def fetch(db, table, column, select="*", limit=config.PAGE_SIZE):
    """Every row of a table, in order of a column whose values are all different. The database
    hands over a limited number of rows at a time, so each request asks for the rows after the
    last one we were given."""
    params = {"select": select, "order": column, "limit": limit}
    while True:
        response = db.get("/" + table, params=params)
        response.raise_for_status()
        rows = response.json()
        yield from rows
        if len(rows) < limit:
            return
        params[column] = f"gt.{rows[-1][column]}"


def from_bytea(text):
    """The bytes of a bytea (raw bytes) column, which the database sends as \\x and then hexadecimal."""
    return bytes.fromhex(text[2:])


def connect():
    """A connection to the database, set up the way the server sets up its own (bouncemarket/db.py)."""
    # Imported here, not at the top: it needs the database's settings, which a script that only
    # reads a local copy of the rounds can do without.
    from bouncemarket import db as server
    return httpx.Client(base_url=server.client.base_url, headers=server.client.headers, timeout=60)


def rounds(db=None):
    """Every logged round, oldest first, with its path and buys unpacked.

    Each is the row from the rounds table, with "path" as [(x, y)] and "buys" as
    [(frame, seen_frame, key, side, price, points)], plus:
    - "states": the ball's exact [(x, y, vx, vy)] at every frame, from playing the drop again,
      or None if playing it again didn't give the path that was saved. That happens if the
      physics (bouncemarket/game/) has changed since: check out the round's "commit_id" to replay it.
    - "bot_buys": the counterparty's buys as [(frame, side)], worked out again under the rules
      the round was played by (its "rules" version): from the path alone for version 1, and
      from the path, start_x and the player buys from version 2 on, today's Counterparty
      (with batches one frame long before version 5). They are only right if those rules
      haven't changed since without a new version.
    - "prices_for": what a share was charged in the round, by the rules it was played by, as a
      function like pricing.costs_for(): each side's fraction of the shares for version 1, the price
      before the buy for version 2, the market maker's cost of the buy for version 3 (never more
      than 0.99), and the cost of version 4. None from version 5, where a share's price depends
      on the other buys in its batch: charged() gives every version's prices.
    - "timing": the round's timing, as packing.unpack_timing() gives it: when each broadcast was made
      and written to the pages, and for each buy, lined up with "buys", when it was taken and
      the newest broadcast the buyer had been written by then. None for rounds logged before it.
      From rules version 5 the broadcasts include the small "price" messages (see message_kinds()),
      and a buy is taken when it arrives but moves the price only once its batch is cleared.
    """
    db = db or connect()
    for row in fetch(db, "rounds", "id", limit=ROUNDS_PER_REQUEST):
        if row["format"] != packing.LOG_FORMAT:
            raise SystemExit(f"round {row['id']} was packed as format {row['format']}, which this version of the code can't unpack")
        unpack(row)
        row["prices_for"] = PRICES.get(rules(row))
        yield row


def unpack(row):
    """Unpack a row of the rounds table where it stands: its "path", "buys" and "timing", and
    add its "states" and "bot_buys" (see rounds()). What it leaves is plain data, which
    fetch_rounds.py keeps in a file."""
    row["path"] = packing.unpack_path(from_bytea(row["path"]))
    row["buys"] = packing.unpack_buys(from_bytea(row["buys"]))
    states, bucket = physics.replay_drop(row)
    row["states"] = states if physics.positions(states) == row["path"] and bucket == row["bucket"] else None
    row["bot_buys"] = bot_buys(row)
    row["timing"] = packing.unpack_timing(from_bytea(row["timing"])) if row.get("timing") else None


def rules(row):
    """Which pricing and counterparty rules a logged round was played by. Rounds logged before
    the column existed were version 1. Versions 2 to 4 have the same counterparty; version 3
    charges each buy the market maker's cost (pricing.costs_for_net()), not the price before it, and
    version 4 lets that cost go up to 1.00, where 3 stopped at 0.99. Version 5 clears the buys
    in batches of pricing.BATCH_FRAMES frames, every share in a batch at one price for each side
    (pricing.batch_costs()), and a counterparty trader goes by the player buys of the batches
    before its own; until then it saw every player buy made before its frame. Version 5 was
    dropped on 15 December 2026, and rounds since are played by version 4 again."""
    version = row.get("rules", 1)
    if version not in (1, 2, 3, 4, 5) or version > max(RULES_VERSION, 5):
        raise SystemExit(f"round {row['id']} was played by rules version {version}, which this version of the code doesn't have")
    return version


def message_kinds(row):
    """What each of a round's broadcasts (row["timing"]["broadcasts"]) was: "game", with the
    state of the game and the ball's next positions, or, from rules version 5, "price", the small
    message sent at the end of a batch that moved the price when no "game" message was due. The
    log doesn't say which, so it is worked out again by the rules of broadcast() in
    bouncemarket/broadcast.py: a "game" message first, then one whenever the final stretch has
    begun or the pages would run low on positions, and a "price" message for any other. The
    frame of each is taken from when it was made, so one made right at a frame's edge could come
    out wrong."""
    broadcasts = row["timing"]["broadcasts"]
    if rules(row) < 5:
        return ["game"] * len(broadcasts)
    close, sent, kinds = row["close_frame"], 0, []
    for built, *_ in broadcasts:
        frame = int(built / physics.FRAME_SECONDS)
        final_stretch = frame >= close - config.FINAL_STRETCH_FRAMES
        if kinds and not final_stretch and sent > frame + config.BUFFER_FRAMES + config.FRAMES_PER_BROADCAST:
            kinds.append("price")
            continue
        end = min(frame + (config.BUFFER_FRAMES if final_stretch else config.EARLY_AHEAD_FRAMES) + 1, len(row["path"]))
        if frame < close:
            end = min(end, close + config.BUFFER_FRAMES)  # no further than the last row while betting is open
        sent = max(sent, end)
        kinds.append("game")
    return kinds


def bot_buys(row):
    """The counterparty's buys in a logged round, as [(frame, side)], under the rules it was played by."""
    if rules(row) == 1:
        return counterparty_v1(row["path"], row["close_frame"])
    batch_frames = pricing.BATCH_FRAMES if rules(row) >= 5 else 1
    bot = counterparty.Counterparty(row["path"], row["close_frame"], row["start_x"], batch_frames)
    bot.advance(row["close_frame"], row["buys"])
    return bot.buys


def batches(row):
    """The batches of a round played by rules version 5 or later, as pricing.batches() gives
    them: for each batch anything was bought in, its number, the frame it was cleared at, the
    net before it, the shares it bought on each side and what each was charged."""
    return pricing.batches([*row["bot_buys"], *((buy[0], buy[3]) for buy in row["buys"])], row["close_frame"])


def shares_before(row):
    """For each player buy of a logged round, in order, the shares in the price it was charged
    against, as (players, counterparty), each {"left": ..., "right": ...}. Up to rules version 4
    that is every player buy before it and the counterparty's up to its own frame. From 5 it is
    every buy in the batches before its own: those cleared by the time it arrived, and so in the
    price its buyer had been sent (the buys in its own batch are in batches())."""
    batched = rules(row) >= 5
    comes_before = (lambda frame, then: pricing.batch_of(frame) < pricing.batch_of(then)) if batched else (lambda frame, then: frame <= then)
    players, bots = {"left": 0, "right": 0}, {"left": 0, "right": 0}
    counted = taken = 0
    out = []
    for frame, seen, key, side, price, points in row["buys"]:
        while taken < len(row["bot_buys"]) and comes_before(row["bot_buys"][taken][0], frame):
            bots[row["bot_buys"][taken][1]] += 1
            taken += 1
        if batched:
            while counted < len(row["buys"]) and comes_before(row["buys"][counted][0], frame):
                players[row["buys"][counted][3]] += 1
                counted += 1
        out.append((dict(players), dict(bots)))
        if not batched:
            players[side] += 1
    return out


def nets(row):
    """For each player buy, in order, how many more shares had been bought on the left than on
    the right in the price it was charged against, players' and the counterparty's together (see
    shares_before())."""
    return [players["left"] - players["right"] + bots["left"] - bots["right"] for players, bots in shares_before(row)]


def nets_at(row, frames):
    """The same net in the price as it stood at the start of each frame given: up to rules
    version 4, every buy made before that frame; from 5, every buy in the batches cleared by then."""
    batched = rules(row) >= 5
    moved_at = lambda frame: pricing.cleared_at(pricing.batch_of(frame), row["close_frame"]) if batched else frame + 1
    moves = sorted((moved_at(frame), SIGN[side]) for frame, side in [*row["bot_buys"], *((buy[0], buy[3]) for buy in row["buys"])])
    at, ahead = [moved for moved, sign in moves], [0]
    for moved, sign in moves:
        ahead.append(ahead[-1] + sign)
    return [ahead[bisect.bisect_right(at, frame)] for frame in frames]


def charged(row):
    """What each player buy of a logged round should have been charged, in order, by the rules
    it was played by: up to version 4, the price of the shares before it (shares_before()); from
    5, the price its whole batch was cleared at. It is the logged price, unless the pricing or
    the counterparty has changed since without a new version."""
    if rules(row) >= 5:
        costs = {batch["batch"]: batch["costs"] for batch in batches(row)}
        return [costs[pricing.batch_of(buy[0])][buy[3]] for buy in row["buys"]]
    price = PRICES[rules(row)]
    return [price(players["left"] + bots["left"], players["right"] + bots["right"])[buy[3]] for (players, bots), buy in zip(shares_before(row), row["buys"])]


def prices_v1(left, right):
    """The pricing of version 1 rounds: each side's fraction of all the shares bought, counting
    3 pretend shares on each side so both started at 0.50."""
    left, right = left + 3, right + 3
    left_price = min(0.99, max(0.01, round(left / (left + right), 2)))
    return {"left": left_price, "right": round(1 - left_price, 2)}


def costs_v3(left, right):
    """What a share was charged in version 3 rounds: today's cost, but never more than 0.99."""
    return {side: min(0.99, cost) for side, cost in pricing.costs_for(left, right).items()}


def costs_for_net(version, net):
    """What a share alone was charged in a round played by rules version 3 or later, as
    pricing.costs_for_net() gives it for today's rules: from version 5, a share alone in its
    batch, and what the buy buttons showed."""
    return costs_v3(net, 0) if version == 3 else pricing.costs_for_net(net)


PRICES = {1: prices_v1, 2: pricing.prices_for, 3: costs_v3, 4: pricing.costs_for}  # what a share was charged, by rules version, up to 4


def counterparty_v1(path, close_frame):
    """The counterparty's buys under its first rules, which played every round logged before the
    counterparty column existed: one share at the drop, then one at a time on whichever half of
    the board the ball was in, every 60 frames with the ball at the top, speeding up to every 6
    by its height when betting closed."""
    bottom = max(1, path[close_frame][1])
    buys = []
    frame = 0
    while frame < close_frame:
        x, y = path[frame]
        buys.append((frame, "left" if x < board.WIDTH / 2 else "right"))
        depth = min(1, max(0, y / bottom))
        frame += round(60 - (60 - 6) * depth)
    return buys


def names(db=None):
    """The name of every player who has claimed one, by their key in the round log: {key: name}."""
    db = db or connect()
    name_by_id = {row["id"]: row["name"] for row in fetch(db, "players", "id", select="id,name")}
    return {row["key"]: name_by_id[row["id"]] for row in fetch(db, "player_keys", "key") if row["id"] in name_by_id}

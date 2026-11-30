"""The market of the round being played: whether shares can be bought right now, the buys waiting
for their batch, and clearing each batch at one price.

The prices themselves are worked out in game/pricing.py; this applies them to the shares the
players and the counterparty have bought so far. A buy isn't taken the moment it arrives: it
waits in game["orders"] until its batch is over (BATCH_FRAMES, a tenth of a second), and the
whole batch is then cleared together (see clear_due()). Until then it is in nobody's price.
Its request hears how it went (see tell()) only after every page has been sent the new price.
"""
import collections
import time
import traceback

from bouncemarket import state
from bouncemarket.game import physics, pricing

SIGN = {"left": 1, "right": -1}


def current_frame():
    """How many frames have passed since the ball dropped."""
    return int((time.time() - state.game["started_at"]) / physics.FRAME_SECONDS)


def arrival_frame():
    """The frame a buy arriving now counts as made at, which decides its batch: the frame it
    is, but never one in a batch already cleared. That can only be asked for if the clock has
    gone back, or by a round taken over from a server whose clock was ahead of ours (see
    take_over()): the buy then goes in the batch being filled, and no batch is cleared twice."""
    return max(current_frame(), state.game["cleared_frame"])


def betting_open(frame=None):
    """Shares can be bought from the moment the ball drops until it reaches close_frame.
    Asks about the frame given, or about right now if none is."""
    if frame is None:
        frame = current_frame()
    return state.game["dropping"] and frame < state.game["close_frame"]


def net():
    """How many more shares have been bought on the left than on the right in the batches
    cleared so far this round, by players and the counterparty together.

    The counterparty never collects on its shares. They only move the price, towards its guess
    at where the ball will land. Its buys are worked out as each batch is cleared (see
    clear_due()), and counted here from then on.
    """
    if not state.game["dropping"]:
        return 0
    theirs = sum(SIGN[side] for frame, side in state.game["counterparty"].buys if frame < state.game["cleared_frame"])
    return state.game["shares"]["left"] - state.game["shares"]["right"] + theirs


def prices():
    """Each side's price as of the last batch cleared: the chance the market gives it. What a
    share is charged is about costs(), a little more, as buying moves the price."""
    return pricing.prices_for_net(net())


def costs():
    """What a share on each side would be charged if it were the only one in the next batch:
    what the buy buttons show. With other buys in its batch it is charged more or less than
    this (see batch_costs())."""
    return pricing.costs_for_net(net())


def seconds_to_next_batch():
    """How long until the batch being filled now is due to be cleared: what broadcast() sleeps
    between looks while the ball is falling. A moment more than to the frame itself, so that
    the clock has surely reached it."""
    elapsed = time.time() - state.game["started_at"]
    batch_seconds = pricing.BATCH_FRAMES * physics.FRAME_SECONDS
    return max(0.001, (int(elapsed / batch_seconds) + 1) * batch_seconds - elapsed + 0.0005)


def add_order(frame, seen_frame, player_id, side, timing, answer):
    """Keep a buy until its batch is cleared. frame is the server's frame when it arrived (see
    arrival_frame()), which decides its batch; seen_frame and timing go into the round log with
    it (see buy()). answer is told how it went, once it has been cleared and every page has
    been sent the new price (see tell()): its set_result() is given ("bought", price), or
    ("poor", None) if the player couldn't afford it at the batch's price, or ("moved", None) if
    the game went to a new server first (see drop_orders()), or ("failed", None) if clearing its
    batch went wrong (see clear_due())."""
    state.game["orders"].append({"frame": frame, "seen_frame": seen_frame, "player": player_id, "side": side, "timing": timing, "answer": answer})


def waiting(player_id):
    """Whether this player has a buy waiting for its batch."""
    return any(order["player"] == player_id for order in state.game["orders"])


def clear_due():
    """Clear every batch whose time is up, oldest first: each one BATCH_FRAMES after it began,
    which for the last is the frame betting closes at. Returns how each of their buys went, as
    [(order, outcome, price)], for tell().

    It is called at every batch's end by broadcast(), which sends every page the new price and
    only then tells the buyers, and before a payout and before a handover. Only the server that
    has the game clears: while the game is moving to a new server, nothing changes here (see
    hand_over()).
    """
    game = state.game
    if not game["dropping"] or game["role"] != "live":
        return []
    frame = current_frame()
    # Every buy made before this frame is due: the batches that are over, or all of them once betting has closed.
    due = game["close_frame"] if frame >= game["close_frame"] else pricing.batch_of(frame) * pricing.BATCH_FRAMES
    if due <= game["cleared_frame"]:
        return []
    outcomes = []
    while game["orders"] and game["orders"][0]["frame"] < due:
        batch = pricing.batch_of(game["orders"][0]["frame"])
        count = sum(1 for order in game["orders"] if pricing.batch_of(order["frame"]) == batch)
        orders, game["orders"] = game["orders"][:count], game["orders"][count:]
        try:
            outcomes += clear_batch(batch, orders)
        except Exception:
            # Nothing here should go wrong. If it does, clear_batch() has put everything back
            # as it was, these buys are told so, and the game goes on: broadcast() calls this,
            # and must never stop.
            traceback.print_exc()
            outcomes += [(order, "failed", None) for order in orders]
    game["counterparty"].advance(due - 1, game["buys"])  # its buys in the batches no player bought in
    game["cleared_frame"] = due
    return outcomes


def clear_batch(batch, orders):
    """Clear one batch: the players' buys waiting in it, in the order they arrived, and the
    counterparty's buys in the same frames, all at the batch's one price for each side. Returns
    how each buy went, as [(order, outcome, price)].

    A player who can't afford all their buys at that price has the last of them turned down.
    That changes what the batch buys, and so its price, so one buy at a time is turned down,
    the latest to arrive of those that can't be paid for, and the price worked out again, until
    everyone left can pay. A buy turned down has moved nobody's price, and isn't in the round log.

    Either the whole batch is taken or none of it: if anything goes wrong part-way, the
    players and the round are put back as they were before it, and the error passed on.
    """
    game = state.game
    start = batch * pricing.BATCH_FRAMES
    end = pricing.cleared_at(batch, game["close_frame"])
    # The traders' buys in this batch, made seeing only the batches cleared before it.
    game["counterparty"].advance(end - 1, game["buys"])
    bought = {"left": 0, "right": 0}  # by the counterparty, in this batch
    before = game["shares"]["left"] - game["shares"]["right"]
    for frame, side in game["counterparty"].buys:
        if frame < start:
            before += SIGN[side]
        elif frame < end:
            bought[side] += 1
    # A player the server no longer knows can't be charged (see events(), which forgets a new
    # guest it turns away).
    turned_down = [order for order in orders if order["player"] not in state.players]
    theirs = collections.defaultdict(list)  # each player's buys still in the batch, as their places in orders
    wanted = collections.defaultdict(collections.Counter)  # and how many of them are on each side
    sides = collections.Counter()
    for place, order in enumerate(orders):
        if order["player"] in state.players:
            theirs[order["player"]].append(place)
            wanted[order["player"]][order["side"]] += 1
            sides[order["side"]] += 1
    # Only a player with under 1 point a buy can ever be short, as no share costs more.
    may_be_short = [player_id for player_id, places in theirs.items() if state.players[player_id]["points"] < len(places)]
    turns = 0
    while True:
        costs = pricing.batch_costs(before, bought["left"] + sides["left"], bought["right"] + sides["right"])
        # If a player can't pay for all their buys, their last is one they can't pay for.
        short = [theirs[player_id][-1] for player_id in may_be_short if theirs[player_id]
                 and round(wanted[player_id]["left"] * costs["left"] + wanted[player_id]["right"] * costs["right"], 2) > state.players[player_id]["points"]]
        if not short:
            break
        # The latest of them to arrive goes. After TURNS_ONE_BY_ONE of those, so that a flood of
        # buys nobody can pay for can't hold the game up, the last buy of every player who is short.
        turns += 1
        for place in ([max(short)] if turns <= TURNS_ONE_BY_ONE else short):
            order = orders[place]
            theirs[order["player"]].pop()
            wanted[order["player"]][order["side"]] -= 1
            sides[order["side"]] -= 1
            turned_down.append(order)
    kept = [orders[place] for place in sorted(place for places in theirs.values() for place in places)]
    # What a failure would need put back: how long the round's lists are, and each buyer as they stand.
    logged = len(game["buys"])
    buyers = {order["player"]: state.players[order["player"]] for order in kept}
    as_they_were = {player_id: (player["points"], player["spent"], player["shares"]) for player_id, player in buyers.items()}
    shares = dict(game["shares"])
    try:
        for order in kept:
            player, side, price = buyers[order["player"]], order["side"], costs[order["side"]]
            game["buys"].append((order["frame"], order["seen_frame"], order["player"], side, price, player["points"]))
            game["buy_timing"].append(order["timing"])
            player["points"] = round(player["points"] - price, 2)
            player["spent"] = round(player["spent"] + price, 2)
            player["shares"] = {**player["shares"], side: player["shares"][side] + 1}
            game["shares"][side] += 1
    except Exception:
        del game["buys"][logged:], game["buy_timing"][logged:]
        game["shares"] = shares
        for player_id, (points, spent, held) in as_they_were.items():
            buyers[player_id].update(points=points, spent=spent, shares=held)
        raise
    return [(order, "bought", costs[order["side"]]) for order in kept] + [(order, "poor", None) for order in turned_down]


TURNS_ONE_BY_ONE = 200  # how many buys a batch turns down one at a time before it turns down one from every player who is short at once


def tell(outcomes):
    """Tell each buy's request how it went, as clear_due() gave it, if it is still waiting to
    hear. Kept apart from the clearing so that broadcast() can queue the new price for every
    page first: a buyer isn't to learn what a batch did to the price, from what they were
    charged, before everyone is being sent it."""
    for order, outcome, price in outcomes:
        if not order["answer"].done():
            order["answer"].set_result((outcome, price))


def drop_orders():
    """Give up every buy still waiting for its batch, each answered "moved": the game has gone
    to a new server, which never heard of them. Nothing was charged for them, and each page asks
    the new server again by itself (post() in frontend/game.js)."""
    tell([(order, "moved", None) for order in state.game["orders"]])
    state.game["orders"] = []

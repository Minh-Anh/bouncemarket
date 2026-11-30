"""The market of a round (bouncemarket/market.py): buys wait for their batch, and each batch is
cleared at one price, so that nobody in it is ahead of anyone else."""
import os
import time

import pytest

# Nothing here reaches the database, but db.py won't load without these.
os.environ.setdefault("SUPABASE_URL", "http://fake-db.invalid")
os.environ.setdefault("SUPABASE_KEY", "test-key")

from bouncemarket import market, players, state
from bouncemarket.game import board, counterparty, physics, pricing

# The drop test_game.py uses. Its counterparty first buys at frame 106, so before that the
# price moves only as the players here move it.
START_X, NUDGE_SEED = 134.745077356615, 8702899481109894848
QUIET_FRAMES = 106


class Answer:
    """Stands in for the request waiting to hear how its buy went (see add_order())."""
    result = None

    def done(self):
        return self.result is not None

    def set_result(self, result):
        self.result = result


@pytest.fixture(autouse=True)
def a_drop(monkeypatch):
    """A round being played, at whatever frame the test says it is (now["frame"])."""
    states, bucket = physics.simulate_drop(START_X, 400.0, 0.85, 0.003, NUDGE_SEED)
    path = physics.positions(states)
    close_frame = next(i for i, (x, y) in enumerate(path) if y > board.LAST_ROW_Y) - 12
    kept = dict(state.game)
    state.players.clear()
    state.game.update(
        role="live", dropping=True, path=path, bucket=bucket, close_frame=close_frame,
        counterparty=counterparty.Counterparty(path, close_frame, START_X),
        shares={"left": 0, "right": 0}, buys=[], buy_timing=[], orders=[], cleared_frame=0,
    )
    now = {"frame": 0}
    monkeypatch.setattr(market, "current_frame", lambda: now["frame"])
    yield now
    state.players.clear()
    state.game.clear()
    state.game.update(kept)


def order(player_id, side, frame, shares=1):
    """Put a player's buys in the batch of this frame, and return the answers they wait for."""
    state.players.setdefault(player_id, players.new_player())
    answers = [Answer() for _ in range(shares)]
    for answer in answers:
        market.add_order(frame, None, player_id, side, (frame / 60, None, None), answer)
    return answers


def clear():
    """Clear the batches that are due and tell their buyers, as broadcast() does. Returns whether any were."""
    before = state.game["cleared_frame"]
    market.tell(market.clear_due())
    return state.game["cleared_frame"] > before


def paid(answers):
    assert all(answer.result[0] == "bought" for answer in answers), [answer.result for answer in answers]
    return [answer.result[1] for answer in answers]


def test_a_buy_waits_for_its_batch(a_drop):
    shown = market.costs()["left"]
    (answer,) = order("ann", "left", 3)
    a_drop["frame"] = 5  # the batch of frames 0 to 5 isn't over
    assert not clear() and not answer.done() and market.waiting("ann")
    assert market.prices()["left"] == 0.5 and state.players["ann"]["points"] == 10 and state.game["buys"] == []
    a_drop["frame"] = 6
    outcomes = market.clear_due()
    # Cleared, and in the price, but its buyer hears only when told: after every page has been sent the price.
    assert market.prices()["left"] == pricing.prices_for_net(1)["left"] and not answer.done()
    market.tell(outcomes)
    assert answer.result == ("bought", shown)  # alone in its batch, it costs what the button showed
    assert not market.waiting("ann") and state.players["ann"]["shares"] == {"left": 1, "right": 0}
    assert state.players["ann"]["points"] == round(10 - shown, 2) == round(10 - state.players["ann"]["spent"], 2)
    assert state.game["buys"] == [(3, None, "ann", "left", shown, 10)] and state.game["buy_timing"] == [(0.05, None, None)]
    assert market.prices()["left"] == pricing.prices_for_net(1)["left"] and not clear()


def test_opposite_buys_in_one_batch_cancel_out(a_drop):
    """One account pushing the price and another buying the other side straight after gain
    nothing by it: in the same batch, each is the other's seller, at the price as it stood."""
    pushed, answered = order("feeder", "right", 0, 5), order("parent", "left", 1, 5)
    a_drop["frame"] = 6
    clear()
    assert paid(pushed) == [0.5] * 5 and paid(answered) == [0.5] * 5
    assert market.prices() == {"left": 0.5, "right": 0.5}


def test_answering_a_push_inside_its_batch_gains_nothing(a_drop):
    """However many shares are bought against a push in its own batch, they are charged the
    price as it stood before it, not the price the push has made."""
    pushed, answered = order("feeder", "right", 0, 10), order("parent", "left", 1, 5)
    a_drop["frame"] = 6
    clear()
    assert paid(answered) == [0.5] * 5 and paid(pushed) == [0.55] * 10
    # The push paid for its move, 5 shares to the right, which is still there for the next batch.
    assert 0 <= 10 * 0.55 - (5 * 0.5 + sum(pricing.costs_for_net(-shares)["right"] for shares in range(5))) < 0.1
    assert market.net() == -5 and market.prices()["left"] == 0.33


def test_a_push_is_everyones_to_answer(a_drop):
    """A push alone in a batch pays the whole cost of its move, as it always did. Whoever buys
    the other side can only be in a later batch, cleared after everyone has been sent the new
    price, and shares that batch's price with everyone else who answered."""
    pushed = order("feeder", "right", 0, 5)
    a_drop["frame"] = 6
    clear()
    one_by_one = [pricing.costs_for_net(-shares)["right"] for shares in range(5)]  # 0.52, 0.55, 0.59, 0.62, 0.66
    assert paid(pushed) == [0.59] * 5 and 0 <= 5 * 0.59 - sum(one_by_one) < 0.05
    assert market.prices()["left"] == 0.33 and market.costs()["left"] == 0.34
    first, second = order("parent", "left", 7, 5), order("anyone", "left", 11, 5)
    a_drop["frame"] = 12
    clear()
    # Ten shares take the price from 5 behind to 5 ahead, at an average of 0.50 each: nothing left in it.
    assert paid(first) == paid(second) == [0.5] * 5
    assert market.net() == 5


def test_a_batch_costs_what_its_shares_cost_one_by_one(a_drop):
    """The buyers of a batch pay together what its shares would have cost one after another,
    and never less, so the market maker gives away no more than before."""
    order("ann", "left", 0, 7), order("bob", "right", 2, 3), order("cat", "left", 5, 2)
    a_drop["frame"] = 6
    clear()
    total = sum(buy[4] for buy in state.game["buys"])
    move = sum(pricing.costs_for_net(net)["left"] for net in range(6))  # 6 more on the left than on the right
    assert len(state.game["buys"]) == 12 and 0 <= total - (move + 3) < 0.09  # and 3 pairs, at 1 point a pair
    assert {buy[3]: buy[4] for buy in state.game["buys"]} == pricing.batch_costs(0, 9, 3)
    assert [buy[2] for buy in state.game["buys"]] == ["ann"] * 7 + ["bob"] * 3 + ["cat"] * 2  # logged in the order they arrived


def test_a_player_gets_only_what_they_can_afford(a_drop):
    state.players["poor"] = {**players.new_player(), "points": 1.2}
    answers = order("poor", "left", 0, 4)
    others = order("ann", "right", 1, 1)
    a_drop["frame"] = 6
    clear()
    # Four Left and one Right would be 0.54 a Left share, and three 0.53: more than 1.2 points
    # either way. Two are 0.51 each, and that is the price, as the two turned down are in nobody's.
    assert [answer.result for answer in answers] == [("bought", 0.51), ("bought", 0.51), ("poor", None), ("poor", None)]
    assert paid(others) == [0.5] and state.players["poor"]["points"] == 0.18
    assert len(state.game["buys"]) == len(state.game["buy_timing"]) == 3 and market.net() == 1


def test_one_players_buys_they_cant_afford_cost_nobody_else_theirs(a_drop):
    """The latest buy that can't be paid for goes first, one at a time. So a player who asks
    for more than they can pay for doesn't push the price past what another can."""
    state.players["xan"] = {**players.new_player(), "points": 0.55}
    state.players["yve"] = {**players.new_player(), "points": 0.56}
    first, others = order("xan", "left", 0, 1), order("yve", "left", 1, 3)
    a_drop["frame"] = 6
    clear()
    # Four Left alone would be 0.57 each, which neither can pay, and three 0.56. Two are 0.54.
    assert [answer.result for answer in first + others] == [("bought", 0.54), ("bought", 0.54), ("poor", None), ("poor", None)]


def test_the_last_batch_is_cleared_when_betting_closes(a_drop):
    close = state.game["close_frame"]
    assert close % pricing.BATCH_FRAMES  # the close falls inside a batch
    a_drop["frame"] = close - 1
    clear()
    (answer,) = order("ann", "left", close - 1)
    a_drop["frame"] = close
    assert clear() and answer.result[0] == "bought" and state.game["cleared_frame"] == close
    # A buy can't be put in a batch that is already cleared, whatever the clock says.
    a_drop["frame"] = close - 3
    assert market.arrival_frame() == close and not market.betting_open(market.arrival_frame()) and not clear()


def test_the_log_gives_every_price_again(a_drop):
    """What the round log keeps (each buy's frame and side) is enough to work every price out
    again, the counterparty's buys included: see batches() and analysis/reader.py."""
    for frame, player, side, shares in [(2, "ann", "left", 3), (3, "bob", "right", 1), (140, "ann", "right", 6), (141, "cat", "left", 2), (300, "bob", "left", 4), (500, "cat", "right", 9)]:
        a_drop["frame"] = frame
        clear()
        order(player, side, frame, shares)
    a_drop["frame"] = state.game["close_frame"]
    clear()
    bots = counterparty.Counterparty(state.game["path"], state.game["close_frame"], START_X)
    bots.advance(state.game["close_frame"], state.game["buys"])
    assert bots.buys == state.game["counterparty"].buys and len(bots.buys) > 10
    everything = [(buy[0], buy[3]) for buy in state.game["buys"]] + bots.buys
    costs = {batch["batch"]: batch["costs"] for batch in pricing.batches(everything, state.game["close_frame"])}
    assert len(state.game["buys"]) == 25
    assert all(price == costs[pricing.batch_of(frame)][side] for frame, seen, player, side, price, points in state.game["buys"])
    assert market.net() == sum(1 if side == "left" else -1 for frame, side in everything)


def test_a_handover_leaves_waiting_buys_alone(a_drop):
    (answer,) = order("ann", "left", 0)
    a_drop["frame"] = 30
    state.game["role"] = "moving"  # nothing changes while the game is being handed over
    assert not clear() and not answer.done()
    market.drop_orders()  # taken: the page is told to ask the new server
    assert answer.result == ("moved", None) and state.game["orders"] == []
    assert state.players["ann"]["points"] == 10 and state.game["buys"] == []


def test_clearing_never_stops_the_game(a_drop, capsys):
    """A buy from a player the server has forgotten is turned down. And if clearing a batch
    ever goes wrong, none of it is taken, its buys are told so, and the batches after it are
    still cleared."""
    (gone,) = order("gone", "left", 0)
    del state.players["gone"]
    (kept,) = order("ann", "right", 1)
    a_drop["frame"] = 6
    clear()
    assert gone.result == ("poor", None) and kept.result == ("bought", pricing.costs_for_net(0)["right"])
    first, broken = order("bob", "left", 7, 2), order("ann", "left", 8)
    ann = dict(state.players["ann"])
    state.players["ann"]["shares"] = None  # something that can't happen
    (after,) = order("cat", "left", 12)
    a_drop["frame"] = 18
    assert clear() and [answer.result for answer in first + broken] == [("failed", None)] * 3 and after.result[0] == "bought"
    assert "TypeError" in capsys.readouterr().err
    # Nobody in the batch that failed was charged, bob's buys before the broken one included, and none is in the log.
    assert state.players["bob"]["points"] == 10 and state.players["bob"]["shares"] == {"left": 0, "right": 0}
    assert state.players["ann"] == {**ann, "shares": None} and [buy[2] for buy in state.game["buys"]] == ["ann", "cat"]
    assert len(state.game["buy_timing"]) == 2 and state.game["shares"] == {"left": 1, "right": 1}


def test_a_flood_of_buys_nobody_can_pay_for_is_cleared_quickly(a_drop):
    """Three thousand buys in one batch from players with points for one each: each gets one,
    and the game isn't held up."""
    answers = {}
    for number in range(300):
        state.players[f"p{number}"] = {**players.new_player(), "points": 1.0}
    for buy in range(10):
        for number in range(300):
            answers.setdefault(number, []).extend(order(f"p{number}", "left", buy // 2))
    a_drop["frame"] = 6
    began = time.perf_counter()
    clear()
    assert time.perf_counter() - began < 1
    # 300 Left shares carry the price to 1.00 well before the last, so each costs 0.99.
    assert all([answer.result[0] for answer in theirs] == ["bought"] + ["poor"] * 9 for theirs in answers.values())
    assert market.net() == 300 and {buy[4] for buy in state.game["buys"]} == {0.99} == {pricing.batch_costs(0, 300, 0)["left"]}

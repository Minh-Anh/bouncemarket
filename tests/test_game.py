"""The rules of the game (bouncemarket/game/): the same inputs must always give the same round."""
from bouncemarket.game import board, counterparty, names, physics, pricing

# A drop played on 28 November 2026: where it started, and the seed of its hidden nudges.
START_X, NUDGE_SEED = 134.745077356615, 8702899481109894848
GRAVITY, BOUNCE, NUDGE = 400.0, 0.85, 0.003
BUFFER_FRAMES = 12


def drop():
    states, bucket = physics.simulate_drop(START_X, GRAVITY, BOUNCE, NUDGE, NUDGE_SEED)
    path = physics.positions(states)
    last_row_frame = next(i for i, (x, y) in enumerate(path) if y > board.LAST_ROW_Y)
    return states, bucket, path, last_row_frame - BUFFER_FRAMES


def test_a_drop_replays_exactly():
    """The round log saves five numbers for a drop, and relies on them giving this path for ever."""
    states, bucket, path, close_frame = drop()
    assert (len(states), bucket, close_frame) == (662, "right", 639)
    assert states[-1] == (287.34946835161173, 552.1157739745472, 93.84337249626647, 240.20652077954853)
    assert (path[100], path[-1]) == ((68.2, 111.5), (287.3, 552.1))
    numbers = {"start_x": START_X, "gravity": GRAVITY, "bounce": BOUNCE, "nudge": NUDGE, "nudge_seed": NUDGE_SEED}
    assert physics.replay_drop(numbers) == (states, bucket)


def test_the_nudges_change_the_drop():
    nudged, _ = physics.simulate_drop(START_X, GRAVITY, BOUNCE, NUDGE, NUDGE_SEED)
    plain, _ = physics.simulate_drop(START_X, GRAVITY, BOUNCE)
    assert physics.positions(nudged) != physics.positions(plain)
    # A round saved before the nudges has no seed, and replays without them.
    assert physics.replay_drop({"start_x": START_X, "gravity": GRAVITY, "bounce": BOUNCE})[0] == plain


def test_the_board():
    assert len(board.PINS) == sum(range(2, board.ROWS + 2))
    assert board.PINS[-1][1] == board.LAST_ROW_Y
    # The last row's center pin caps the divider between the buckets.
    assert any(x == board.WIDTH / 2 and y == board.LAST_ROW_Y for x, y in board.PINS)


def test_prices():
    assert pricing.prices_for_net(0) == {"left": 0.5, "right": 0.5}
    assert pricing.prices_for_net(7)["left"] == 0.73 and pricing.prices_for_net(14)["left"] == 0.88
    assert pricing.prices_for(10, 3) == pricing.prices_for_net(7)
    for net in range(-100, 101):
        price = pricing.prices_for_net(net)
        assert 0.01 <= price["left"] <= 0.99 and round(price["left"] + price["right"], 2) == 1


def test_costs():
    assert pricing.costs_for_net(0) == {"left": 0.52, "right": 0.52}
    assert pricing.costs_for_net(36)["left"] == 0.99 and pricing.costs_for_net(37) == {"left": 1.0, "right": 0.01}
    # Buying both sides gains nothing: a Left share, then a Right share back, cost exactly the 1 point the pair pays.
    for net in range(-36, 36):
        assert round(pricing.costs_for_net(net)["left"] + pricing.costs_for_net(net + 1)["right"], 2) == 1


def test_a_batch_is_charged_one_price():
    # Rules version 5's pricing, kept for the analysis of the rounds played by it.
    # One share alone in a batch costs what it always did.
    for net in range(-60, 61):
        assert pricing.batch_costs(net, 1, 0)["left"] == pricing.costs_for_net(net)["left"]
        assert pricing.batch_costs(net, 0, 1)["right"] == pricing.costs_for_net(net)["right"]
    # Opposite buys cancel out: equal buys on both sides are charged the price as it stood.
    assert pricing.batch_costs(0, 5, 5) == {"left": 0.5, "right": 0.5}
    assert pricing.batch_costs(7, 2, 2) == pricing.prices_for_net(7)
    # A side that is all but sure is never to be had under 1.00, with buys against it or without.
    assert pricing.batch_costs(41, 1, 3)["left"] == pricing.batch_costs(41, 2, 2)["left"] == pricing.costs_for_net(41)["left"] == 1
    # The side with more buys pays for the move it made: alone, the average of the price along it.
    assert pricing.batch_costs(0, 5, 0)["left"] == 0.59 and pricing.batch_costs(0, 0, 10)["right"] == 0.67
    # With buys against it, it pays the price as it stood for that many of its shares, and the
    # move for the rest. The side with fewer pays the price as it stood, however big the move:
    # being on the other side of a push gets nobody a better price than the one that was showing.
    assert pricing.batch_costs(0, 3, 1) == {"left": 0.53, "right": 0.5}
    assert pricing.batch_costs(0, 5, 10) == {"left": 0.5, "right": 0.55} and pricing.batch_costs(0, 1, 30)["left"] == 0.5
    for net in range(-40, 41, 5):
        for left in range(12):
            for right in range(12):
                costs = pricing.batch_costs(net, left, right)
                assert 0.01 <= costs["left"] <= 1 and 0.01 <= costs["right"] <= 1
                # The price as it stood, or 1.00 for a side 38 or more ahead, where the price shows 0.99.
                standing = pricing.prices_for_net(net) if abs(net) < 38 else pricing.costs_for_net(net)
                if left <= right:
                    assert costs["left"] == standing["left"]
                if right <= left:
                    assert costs["right"] == standing["right"]
                # The batch pays what its net move costs one share at a time, and 1 a pair: never
                # less, and under a cent more for each share on the side that bought more. So no
                # set of batches that is sure to pay can cost less than it pays.
                move = sum(pricing.costs_for_net(net + i)["left"] for i in range(left - right)) + sum(pricing.costs_for_net(net - i)["right"] for i in range(right - left))
                over = round(left * costs["left"] + right * costs["right"] - move - min(left, right), 2)
                assert over >= 0
                if abs(net) + left + right < 30:
                    assert over < 0.01 * max(left, right, 1)
    # Never too big to work out, and never free or over 1.00.
    assert pricing.batch_costs(3, 20000, 0)["left"] == 1 == pricing.batch_costs(0, 0, 20000)["right"] == pricing.batch_costs(300, 0, 5300)["left"]
    assert pricing.move_cents(-10 ** 9, 10 ** 9 + 40) == 10 ** 9 - 45 + pricing.move_cents(-45, 85) and pricing.move_cents(50, 7) == 700
    assert pricing.batch_costs(-10 ** 6, 0, 3) == {"left": 0.01, "right": 1.0} and pricing.batch_costs(10 ** 6, 2, 2) == {"left": 1.0, "right": 0.01}
    assert pricing.prices_for_net(-10 ** 6) == {"left": 0.01, "right": 0.99} and pricing.costs_for_net(10 ** 6) == {"left": 1.0, "right": 0.01}


def test_batches():
    assert (pricing.batch_of(5), pricing.batch_of(6), pricing.cleared_at(0, 639), pricing.cleared_at(106, 639)) == (0, 1, 6, 639)
    buys = [(0, "left"), (5, "right"), (13, "left"), (12, "left"), (636, "right")]
    assert pricing.batches(buys, 639) == [
        {"batch": 0, "frame": 6, "net": 0, "left": 1, "right": 1, "costs": {"left": 0.5, "right": 0.5}},
        {"batch": 2, "frame": 18, "net": 0, "left": 2, "right": 0, "costs": pricing.batch_costs(0, 2, 0)},
        {"batch": 106, "frame": 639, "net": 2, "left": 0, "right": 1, "costs": pricing.batch_costs(2, 0, 1)},
    ]


def test_the_counterparty_is_the_same_every_time():
    states, bucket, path, close_frame = drop()
    first = counterparty.Counterparty(path, close_frame, START_X)
    first.advance(close_frame, [])
    assert (len(first.buys), first.buys[:3], first.buys[-1]) == (39, [(106, "left"), (187, "left"), (207, "right")], (610, "right"))
    # Asked a few frames at a time, as the server does, it buys the same.
    second = counterparty.Counterparty(path, close_frame, START_X)
    for frame in range(0, len(path), 6):
        second.advance(frame, [])
    assert second.buys == first.buys
    assert all(frame < close_frame for frame, side in first.buys)
    assert counterparty.shares_by_frame(first.buys, 200) == {"left": 2, "right": 0}


def test_the_counterparty_makes_way_for_players():
    states, bucket, path, close_frame = drop()
    # Five different players have bought by frame 14: (frame, seen frame, player, side, price, points).
    buys = [(10 + player, None, player, "left", 0.5, 10) for player in range(counterparty.COUNTERPARTY_TRADERS)]
    traders = counterparty.Counterparty(path, close_frame, START_X)
    traders.advance(close_frame, buys)
    assert all(frame <= 14 for frame, side in traders.buys)
    # Under rules version 5 the last of them was in the batch cleared at frame 18, and no trader bought from then on.
    batched = counterparty.Counterparty(path, close_frame, START_X, batch_frames=pricing.BATCH_FRAMES)
    batched.advance(close_frame, buys)
    assert all(frame < 18 for frame, side in batched.buys)


def test_the_rules_5_counterparty_saw_a_buy_once_its_batch_was_cleared():
    # Rules version 5 cleared buys in batches; the analysis still reads those rounds back.
    states, bucket, path, close_frame = drop()
    alone = counterparty.Counterparty(path, close_frame, START_X, batch_frames=pricing.BATCH_FRAMES)
    alone.advance(close_frame, [])
    # One player pushes the right 20 shares up at frame 186, in the batch of frames 186 to 191.
    # A trader is due at frame 187, in that same batch, and can't have seen it yet.
    assert (187, "left") in alone.buys
    push = [(186, None, "pusher", "right", 0.5, 10)] * 20
    traders = counterparty.Counterparty(path, close_frame, START_X, batch_frames=pricing.BATCH_FRAMES)
    traders.advance(close_frame, push)
    before = lambda buys: [buy for buy in buys if buy[0] < 192]
    assert before(traders.buys) == before(alone.buys) and traders.buys != alone.buys
    # Today's counterparty, as in rules versions 2 to 4, sees it at once.
    now = counterparty.Counterparty(path, close_frame, START_X)
    now.advance(close_frame, push)
    assert before(now.buys) != before(alone.buys)


def test_usernames():
    for name in ("Sam", "player-4821", "big_bird", "Scunthorpe", "grape", "x" * 16):
        assert names.name_problem(name) is None, name
    for name in ("", "x" * 17, "mr. bean", "-", "__"):
        assert names.name_problem(name) == names.BAD_CHARACTERS, name
    for name in ("you", "Y0U", "ad_m1n", "sh1t", "x1488x"):
        assert names.name_problem(name) == names.NOT_ALLOWED, name

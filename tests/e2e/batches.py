"""End-to-end test of the batches buys are cleared in (see batch_costs() in
bouncemarket/game/pricing.py), with the real app served by uvicorn in this process and a fake
database (nothing reaches Supabase). It checks that a buy waits for its batch and is answered
when it is cleared, that opposite buys in one batch cancel out, that a push alone in a batch is
sent to every page in a "price" message before anyone can buy against it and that those who
then do share one price, that a player gets only the buys they can afford, that a reset waits
for a buy that is waiting, that betting closes at the end of a batch, that the round log gives
every price again, and that a handover carries the cleared batches over, clears a waiting buy
late if the new server can't be reached, and tells it to ask the new server if it can.

    uv run -m tests.e2e.batches
"""
import asyncio
import json
import os
import time
import uuid

os.environ["SUPABASE_URL"] = "http://fake-db.invalid"
os.environ["SUPABASE_KEY"] = "test-key"
os.environ.pop("PUBLIC_URL", None)
os.environ.pop("RENDER_EXTERNAL_URL", None)
os.environ.update(MAX_BUYS_PER_ADDRESS="0", MAX_NEW_GUESTS_PER_ADDRESS="0")

import httpx
import uvicorn

from bouncemarket import config, db, handover, market, packing, role, round_log, state
from bouncemarket.game import counterparty, physics, pricing
from bouncemarket.web.app import app


def fake_db(request: httpx.Request):
    if request.method == "GET":
        return httpx.Response(200, json=[])
    if request.url.path.endswith("/player_keys"):
        return httpx.Response(201, json=[{"id": row["id"], "key": i + 1} for i, row in enumerate(json.loads(request.content))])
    return httpx.Response(201, json=[])


db.client = httpx.AsyncClient(base_url="http://fake-db.invalid/rest/v1", transport=httpx.MockTransport(fake_db))
config.COUNTDOWN_SECONDS = 1
made_logs = []
make_entry = round_log.entry


def capture_round_log():
    log = make_entry()
    if log:
        made_logs.append(log)
    return log


round_log.entry = capture_round_log
PORT = 8797
BASE = f"http://127.0.0.1:{PORT}"
BATCH_SECONDS = pricing.BATCH_FRAMES * physics.FRAME_SECONDS
heard = []  # every "game" and "price" message one page was sent, as (event, data, when it arrived, the drop it arrived in)


async def page(client, player, listen=False):
    """Keep a page open, so the server knows the player. One page also notes what it is sent."""
    async with client.stream("GET", f"{BASE}/events", params={"player": player}, timeout=None) as response:
        event = None
        async for line in response.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif listen and line.startswith("data: ") and event in ("game", "price"):
                heard.append((event, json.loads(line[6:]), time.time(), state.game["started_at"]))


async def start_of_batch(first=None):
    """Wait until a batch has just begun, so that buys sent now are surely in it together. With
    first, wait for that batch of a new drop: early on, when the counterparty has bought nothing."""
    if first is not None:
        started = state.game["started_at"]
        while not state.game["dropping"] or state.game["started_at"] == started:
            await asyncio.sleep(0.002)
    while True:
        frame = market.current_frame()
        if market.betting_open(frame) and frame % pricing.BATCH_FRAMES == 0 and (first is None or pricing.batch_of(frame) >= first):
            return pricing.batch_of(frame)
        await asyncio.sleep(0.002)


async def main():
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning", lifespan="on"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    ann, bob, cat, dan, eve = (str(uuid.uuid4()) for _ in range(5))
    async with httpx.AsyncClient() as client:
        pages = [asyncio.create_task(page(client, player, listen=player == ann)) for player in (ann, bob, cat, dan, eve)]
        while len(state.players) < 5:
            await asyncio.sleep(0.05)

        async def buy(player, side):
            sent = time.time()
            response = await client.post(f"{BASE}/buy", json={"player": player, "side": side})
            return response, sent, time.time()

        def prices(answers):
            assert all(response.status_code == 200 for response, sent, back in answers), [response.text for response, sent, back in answers]
            return [response.json()["price"] for response, sent, back in answers]

        # 1. Opposite buys in one batch: nothing is taken until the batch is over, and then they
        # cancel out. Five players buy, so the counterparty's traders have all made way from
        # here on, and every price below is the players' own doing.
        batch = await start_of_batch(first=1)
        drop = state.game["started_at"]
        both_sides = [(ann, "left")] * 3 + [(bob, "right")] * 3 + [(cat, "left"), (eve, "right"), (dan, "left"), (dan, "right")]
        sending = [asyncio.create_task(buy(player, side)) for player, side in both_sides]
        while len(state.game["orders"]) < 10 and market.current_frame() < (batch + 1) * pricing.BATCH_FRAMES - 1:
            await asyncio.sleep(0.002)
        assert len(state.game["orders"]) == 10 and state.game["buys"] == [] and not any(task.done() for task in sending), "this computer is too slow for the test: the buys didn't all arrive within one batch"
        assert state.game["close_frame"] % pricing.BATCH_FRAMES == 0, "betting doesn't close at the end of a batch"
        assert state.players[ann]["points"] == 10 and market.prices() == {"left": 0.5, "right": 0.5} and market.waiting(ann)
        answers = await asyncio.gather(*sending)
        ends = drop + (batch + 1) * BATCH_SECONDS
        assert all(ends - 0.005 <= back <= ends + 0.5 for response, sent, back in answers), [(sent - drop, back - drop) for response, sent, back in answers]
        assert state.game["counterparty"].buys == [], "the counterparty bought this early: start the test again"
        assert prices(answers) == [0.5] * 10 and market.prices() == {"left": 0.5, "right": 0.5}
        assert answers[0][0].json()["points"] == 8.5 and answers[0][0].json()["shares"] == {"left": 3, "right": 0} and state.players[bob]["spent"] == 1.5
        print(f"5 Left and 5 Right in batch {batch}: answered {1000 * min(back - sent for response, sent, back in answers):.0f} to "
              f"{1000 * max(back - sent for response, sent, back in answers):.0f} ms later, when it was cleared, at 0.50 each")

        # 2. A push alone in a batch pays for its whole move, and every page is sent the new
        # price before a buy can be cleared against it.
        batch = await start_of_batch()
        assert state.game["started_at"] == drop
        pushed = prices(await asyncio.gather(*(buy(dan, "right") for _ in range(5))))
        assert pushed == [0.59] * 5 and market.prices()["left"] == 0.33, (pushed, market.prices())
        # The newest message says so: a "price" message, or the "game" message if one was due just
        # then. It was queued for every page before the buys were answered.
        event, data, when, started = heard[-1]
        costs = pricing.costs_for_net(-5)
        if event == "price":
            assert data == [(batch + 1) * pricing.BATCH_FRAMES, 0.33, costs["left"], costs["right"]], data  # the frame every batch is cleared up to
        else:
            assert data["prices"] == {"left": 0.33, "right": 0.67} and data["costs"] == costs and data["frame"] >= (batch + 1) * pricing.BATCH_FRAMES, data
        next_ends = drop + (batch + 2) * BATCH_SECONDS
        assert when < next_ends, "the new price came after the next batch was over"
        print(f"5 Right alone in batch {batch}: 0.59 each, and the page was sent the new price in a {event} message, {data if event == 'price' else data['prices']}, with {1000 * (next_ends - when):.0f} ms of the next batch left")
        # 3. Two players answer it in one batch, and share its price.
        await start_of_batch()
        answers = await asyncio.gather(*[buy(player, "left") for player in [bob, cat] for _ in range(5)])
        assert prices(answers) == [0.5] * 10 and market.net() == 5, (prices(answers), market.net())
        print("5 Left each from two players in a later batch: 0.50 each, with nothing in it for either")

        # 4. A player gets the buys they can afford at the batch's price, and no more. A reset waits.
        state.players[dan]["points"] = 0.6
        await start_of_batch()
        sending = [asyncio.create_task(buy(dan, "right")) for _ in range(3)]
        await asyncio.sleep(0.02)
        refused = await client.post(f"{BASE}/reset", json={"player": dan})
        assert refused.status_code == 400 and refused.json()["error"] == "you can reset once this round is over.", refused.text
        answers = [response for response, sent, back in await asyncio.gather(*sending)]
        assert sorted(response.status_code for response in answers) == [200, 400, 400], [response.text for response in answers]
        assert all(response.json()["error"] == "you don't have enough points." for response in answers if response.status_code == 400)
        print("three buys with points for one: one bought, two turned down, and a reset refused meanwhile")

        # 5. A handover carries the batches cleared so far, and nothing of the buys still waiting.
        await asyncio.sleep(2 * BATCH_SECONDS)
        snapshot = json.loads(json.dumps(handover.handover_snapshot()))
        assert "orders" not in snapshot["game"] and len(snapshot["game"]["buys"]) == 26
        net_then, cleared_then = market.net(), state.game["cleared_frame"]
        bots_then = [buy for buy in state.game["counterparty"].buys if buy[0] < cleared_then]

        # 6. The round log gives every price again, from each buy's frame and side alone.
        while len(made_logs) < 1:
            await asyncio.sleep(0.05)
        log = made_logs[0]
        bots = counterparty.Counterparty(packing.unpack_path(bytes.fromhex(log["path"][2:])), log["close_frame"], log["start_x"])
        bots.advance(log["close_frame"], log["buys"])
        costs = {batch["batch"]: batch["costs"] for batch in pricing.batches([(buy[0], buy[3]) for buy in log["buys"]] + bots.buys, log["close_frame"])}
        assert len(log["buys"]) == 26 and log["rules"] == 5 and bots.buys == []
        assert all(price == costs[pricing.batch_of(frame)][side] for frame, seen, player, side, price, points in log["buys"])
        timing = packing.unpack_timing(bytes.fromhex(log["timing"][2:]))
        games = sum(1 for event, data, when, started in heard if event == "game" and started == drop and data["dropping"])
        told = sum(1 for event, data, when, started in heard if event == "price" and started == drop)
        assert len(timing["buys"]) == 26 and told >= 1 and abs(len(timing["broadcasts"]) - games - told) <= 1, (len(timing["broadcasts"]), games, told)
        print(f"the round log: 26 buys, every price worked out again from the batches; {games} game and {told} price messages, all in its timing")

        # A buy that is waiting when a handover starts isn't cleared while the game is moving. If
        # the new server can't be reached, it is cleared here once the game is ours again, late.
        answers = {"new": httpx.Response(502, text="not yet")}
        handover.peer = httpx.AsyncClient(base_url="http://new-server.invalid", transport=httpx.MockTransport(lambda request: answers["new"]))
        batch = await start_of_batch(first=1)
        sending = asyncio.create_task(buy(ann, "left"))
        while not market.waiting(ann):
            await asyncio.sleep(0.002)
        points = state.players[ann]["points"]
        handing = asyncio.create_task(handover.hand_over(0.3))
        await asyncio.sleep(0.2)
        assert state.game["role"] == "moving" and market.waiting(ann) and not sending.done() and state.players[ann]["points"] == points
        assert await handing == "unreachable" and state.game["role"] == "live"
        response, sent, back = await sending
        assert response.status_code == 200 and response.json()["price"] == 0.52 and back - sent > 0.3, response.text
        print(f"a buy waiting through a handover that failed was cleared {1000 * (back - sent):.0f} ms after it arrived, at its batch's price")
        # If the new server takes the game, the buy is told to ask it, and charged nothing.
        batch = await start_of_batch(first=1)
        sending = asyncio.create_task(buy(ann, "left"))
        while not market.waiting(ann):
            await asyncio.sleep(0.002)
        points = state.players[ann]["points"]
        answers["new"] = httpx.Response(200, json={"instance": "new-server", "took": True})
        assert await handover.hand_over(1) == "taken" and state.game["role"] == "retired" and state.game["orders"] == []
        response, sent, back = await sending
        assert response.status_code == 503 and response.json()["moved"] is True and state.players[ann]["points"] == points
        print("a buy waiting when the game was handed over is answered 'moved', and nothing is charged")
        for task in pages:
            task.cancel()
    server.should_exit = True
    await serve

    # The new server's side: it takes the round over, with the batches the old one had cleared.
    for task in state.game_tasks:
        task.cancel()
    state.game_tasks.clear()
    role.set_role("waiting")
    snapshot["from"] = "old-server"
    assert snapshot["game"]["cleared_frame"] == cleared_then
    # Our clock is a little behind the old server's: the frame it makes is in a batch already cleared.
    snapshot["game"]["started_at"] = time.time() - (cleared_then - 3) * physics.FRAME_SECONDS
    handover.take_over(snapshot)
    for task in state.game_tasks:
        task.cancel()
    assert state.game["orders"] == [] and state.game["cleared_frame"] == cleared_then
    assert market.current_frame() < cleared_then == market.arrival_frame(), "a buy now would go in a batch the old server cleared"
    assert [buy for buy in state.game["counterparty"].buys if buy[0] < cleared_then] == bots_then
    assert sum(1 if side == "left" else -1 for frame, side in bots_then) + state.game["shares"]["left"] - state.game["shares"]["right"] == net_then
    print("the round taken over has the same shares, counterparty buys and cleared batches, and a slow clock can't reopen one")
    print("all checks passed")


asyncio.run(main())

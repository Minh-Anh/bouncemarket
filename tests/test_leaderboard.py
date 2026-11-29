"""The last hour's leaderboard: who is on it, in what order, when it is shown at all, and
filling it in from the round log when the server starts."""
import asyncio
import datetime
import itertools
import json
import os
import time

import httpx
import pytest

# Nothing here reaches the database, but db.py won't load without these.
os.environ.setdefault("SUPABASE_URL", "http://fake-db.invalid")
os.environ.setdefault("SUPABASE_KEY", "test-key")

from bouncemarket import config, db, handover, leaderboard, packing, players, state
from bouncemarket.game import physics

rounds_started = itertools.count(1)


@pytest.fixture(autouse=True)
def fresh_state():
    def clear():
        state.players.clear()
        state.recent_results.clear()
        state.hour_profit = {}
        state.hour_names.clear()
        state.named_points.clear()
        state.streams.clear()
    clear()
    yield
    clear()


def add_player(player_id, name):
    player = players.new_player()
    player["name"], player["loaded"] = name, True
    state.players[player_id] = player
    if name:
        state.named_points[name] = player["points"]
    return player


def landed(results, ago=0):
    """A round that landed this many seconds ago with these results. Each is given a start of
    its own, as rounds are a few seconds apart: only when it landed matters here."""
    leaderboard.note_results(results, float(next(rounds_started)), time.time() - ago)


def message(player_id):
    leaderboard.publish_leaderboard()
    text = leaderboard.leaderboard_message(state.players[player_id], player_id)
    return json.loads(text.split("data: ", 1)[1])


def test_hidden_until_ten_named_players_played():
    for i in range(9):
        add_player(f"id{i}", f"p{i}")
    add_player("guest", None)
    landed({f"id{i}": 1.0 for i in range(9)} | {"guest": 1.0})
    assert message("id0")["hour"] is None  # a guest doesn't count towards the 10
    add_player("id9", "p9")
    landed({"id9": -2.0})
    assert message("id0")["hour"] is not None


def test_ranked_by_last_hour_profit_top_ten_only():
    for i in range(15):
        add_player(f"id{i}", f"p{i:02}")
    # Two rounds: each player's results add up.
    landed({f"id{i}": float(i) for i in range(15)})
    landed({f"id{i}": -0.5 for i in range(15)})
    hour = message("id0")["hour"]
    assert [row["name"] for row in hour] == [f"p{i:02}" for i in range(14, 4, -1)]
    assert hour[0] == {"rank": 1, "name": "p14", "points": 13.5}
    assert not any(row.get("me") for row in hour)  # p00 is 15th, and isn't shown below the top 10
    assert message("id14")["hour"][0]["me"] is True


def test_old_rounds_drop_off():
    for i in range(10):
        add_player(f"id{i}", f"p{i}")
    landed({f"id{i}": 5.0 for i in range(10)}, ago=config.HOUR_SECONDS + 1)
    landed({f"id{i}": 1.0 for i in range(10)})
    assert [row["points"] for row in message("id0")["hour"]] == [1.0] * 10
    state.recent_results.clear()
    landed({f"id{i}": 5.0 for i in range(9)}, ago=config.HOUR_SECONDS + 1)
    landed({"id9": 1.0})
    assert message("id0")["hour"] is None  # only one of them played in the last hour


def test_guest_slotted_in_only_if_in_top_ten():
    for i in range(10):
        add_player(f"id{i}", f"p{i}")
    add_player("guest", None)
    landed({f"id{i}": float(i) for i in range(10)} | {"guest": 4.0})
    hour = message("guest")["hour"]
    assert len(hour) == 10
    assert hour[6] == {"rank": 7, "name": None, "points": 4.0, "me": True}  # after p4, who made the same
    assert hour[-1]["name"] == "p1"  # p0 drops off, just for the guest
    landed({"guest": -10.0})
    assert all(row["name"] for row in message("guest")["hour"])
    assert all(row["name"] for row in message("id0")["hour"])  # other guests are never shown


def test_rename_carries_last_hour():
    for i in range(10):
        add_player(f"id{i}", f"p{i}")
    landed({f"id{i}": float(i) for i in range(10)})
    state.players["id9"]["name"] = "newname"
    assert message("id9")["hour"][0] == {"rank": 1, "name": "newname", "points": 9.0, "me": True}


def test_same_round_counted_once():
    for i in range(10):
        add_player(f"id{i}", f"p{i}")
    landed({f"id{i}": 2.0 for i in range(10)})
    handed = json.loads(json.dumps(list(state.recent_results)))  # as handover_snapshot() sends it
    leaderboard.merge_results(handed)
    assert [row["points"] for row in message("id0")["hour"]] == [2.0] * 10


def fake_round_log(rounds, keys, names):
    """A fake database: rounds as [(seconds ago it started, bucket, [(key, side, price), ...])],
    keys {key: player_id} and names {player_id: name}."""
    def answer(request):
        path, params = request.url.path, request.url.params
        if path.endswith("/rounds"):
            since = datetime.datetime.fromisoformat(params["started_at"][len("gte."):]).timestamp()
            rows = []
            for ago, bucket, buys in rounds:
                started_at = time.time() - ago
                if started_at >= since:
                    packed = packing.pack_buys([(100, 99, key, side, price, 10.0) for key, side, price in buys])
                    rows.append({
                        "started_at": datetime.datetime.fromtimestamp(started_at, datetime.timezone.utc).isoformat(),
                        "frames": 600, "bucket": bucket, "buys": db.to_bytea(packed),
                    })
            return httpx.Response(200, json=rows)
        wanted = params[next(column for column in ("key", "id") if column in params)][len("in.("):-1].split(",")
        if path.endswith("/player_keys"):
            return httpx.Response(200, json=[{"key": key, "id": keys[key]} for key in map(int, wanted) if key in keys])
        if path.endswith("/players"):
            return httpx.Response(200, json=[{"id": player_id, "name": names[player_id]} for player_id in wanted if player_id in names])
        return httpx.Response(404)
    return httpx.AsyncClient(base_url="http://fake-db.invalid/rest/v1", transport=httpx.MockTransport(answer))


def test_load_last_hour_from_round_log(monkeypatch):
    keys = {i + 1: f"id{i}" for i in range(12)}
    names = {f"id{i}": f"p{i:02}" for i in range(11)}  # id11 is a guest
    for name in names.values():
        state.named_points[name] = 10
    rounds = [
        # p00 buys 3 on the winning side at 0.40 and 1 on the other at 0.60: +3 - 1.80 = +1.20.
        (600, "left", [(1, "left", 0.40), (1, "left", 0.40), (1, "left", 0.40), (1, "right", 0.60)]),
        # Everyone else loses what they paid.
        (300, "right", [(key, "left", 0.05 * key) for key in range(2, 13)]),
        # Too long ago to count.
        (config.HOUR_SECONDS + 120, "left", [(1, "left", 0.10)] * 50),
    ]
    monkeypatch.setattr(db, "client", fake_round_log(rounds, keys, names))
    monkeypatch.setattr(config, "IDS_PER_READ", 4)  # several reads of each
    asyncio.run(leaderboard.load_last_hour())
    assert state.hour_profit["id0"] == 1.2
    assert state.hour_profit["id11"] == -0.6  # the guest's result is kept, for their own page
    add_player("guest", None)
    assert [row["name"] for row in message("guest")["hour"]] == ["p00", "p01", "p02", "p03", "p04", "p05", "p06", "p07", "p08", "p09"]
    assert message("guest")["hour"][1]["points"] == -0.1

    # The same rounds again, as when the old server hands them over: nothing counts twice.
    loaded = list(state.recent_results)
    leaderboard.merge_results(json.loads(json.dumps(loaded)))
    assert list(state.recent_results) == loaded

    # A round played here adds to it.
    landed({"id1": 5.0})
    assert message("guest")["hour"][0] == {"rank": 1, "name": "p01", "points": 4.9}

    # A player renamed since the load, by the owner, isn't shown under the old name.
    del state.named_points["p00"]
    assert "p00" not in [row["name"] for row in message("guest")["hour"]]

    # Once they come back, their name in memory is used.
    add_player("id0", "renamed")
    assert "renamed" in [row["name"] for row in message("guest")["hour"]]


def test_handover_snapshot_carries_last_hour():
    for i in range(10):
        add_player(f"id{i}", f"p{i}")
    landed({f"id{i}": float(i) for i in range(10)})
    snapshot = json.loads(json.dumps(handover.handover_snapshot()))
    assert len(snapshot["recent_results"]) == 10
    assert all(len(result) == 4 for result in snapshot["recent_results"])

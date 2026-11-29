"""The leaderboard: every named player ranked by points, kept up to date in memory, and the
part of it each page is sent. Beside it, the last hour's leaderboard: the named players who
played in the last HOUR_SECONDS, ranked by what they made or lost in that time.
"""
import asyncio
import bisect
import collections
import datetime
import time

import httpx

from bouncemarket import config, db, packing, state, streams
from bouncemarket.game import physics


async def load_ranking():
    """Read every named player's id and points from the database, once, when the server starts.

    After that the server keeps the ranking up to date itself. It is the only thing that
    changes anyone's points, so it already knows every change without asking the database.
    If the database can't be reached, we keep trying every 30 seconds. Players who play in
    the meantime are ranked with their newer points, which the database rows don't overwrite.

    The ids go into saved_ids, so that from then on a new visitor's page can start without
    asking the database about them (see get_player()). They are added to what is already
    there, never put in its place: a player who claims a name while the pages are being read
    is added by set_name(), and their row may be too new to be on a page we have read.
    """
    while True:
        try:
            rows = await db.read_all("id,name,points")
        except httpx.HTTPError as error:
            print("Could not load the leaderboard, trying again in 30 seconds:", repr(error))
            await asyncio.sleep(30)
            continue
        for row in rows:
            player = state.players.get(row["id"])
            if player and player["loaded"]:
                # This player has loaded since the server started, so what we hold in memory is
                # newer than the row: they may have renamed themselves while we were reading,
                # and the row's old name mustn't come back onto the leaderboard.
                if player["name"]:
                    state.named_points.setdefault(player["name"], player["points"])
            else:
                state.named_points.setdefault(row["name"], row["points"])
        state.saved_ids.update(row["id"] for row in rows)
        state.game["ranking_loaded"] = True
        publish_leaderboard()
        return


def note_results(results, started_at, landed_at):
    """Remember what each player made or lost in the round that just landed, as
    {player_id: profit}, for the last hour's leaderboard."""
    merge_results([(landed_at, round(started_at, 3), player_id, profit) for player_id, profit in results.items()])


def merge_results(results):
    """Add results, as (landed at, round started at to the millisecond, player_id, profit), to
    recent_results, skipping any round it already has: the same round can come from this
    server, the one before it (see take_over()) and the database (see load_last_hour())."""
    known = {result[1] for result in state.recent_results}
    new = [tuple(result) for result in results if result[1] not in known]
    if new:
        merged = sorted([*state.recent_results, *new])
        state.recent_results.clear()
        state.recent_results.extend(merged)


def round_results(row):
    """What each buyer made or lost in a round from the database's round log, as
    {key: profit}: 1 point for each share on the side the ball landed on, less what they paid."""
    profits = collections.defaultdict(float)
    for _, _, key, side, price, _ in packing.unpack_buys(bytes.fromhex(row["buys"][2:])):  # the database sends a bytea as \x and hexadecimal
        profits[key] += (side == row["bucket"]) - price
    return {key: round(profit, 2) for key, profit in profits.items()}


async def read_in(table, column, values, select):
    """The rows of a table whose column is one of values, asked for a few at a time so the
    request's address doesn't get too long."""
    rows = []
    values = sorted(values)
    for start in range(0, len(values), config.IDS_PER_READ):
        chunk = values[start:start + config.IDS_PER_READ]
        response = await db.client.get(table, params={"select": select, column: f"in.({','.join(map(str, chunk))})"})
        response.raise_for_status()
        rows += response.json()
    return rows


async def load_last_hour():
    """Read the last hour's rounds from the round log, once, when the server starts, so the last
    hour's leaderboard has everyone who played in it, not only those who played on this server:
    after a restart, or when running on your own computer beside the live site.

    The round log knows each buyer by key, so the keys are looked up for player ids, and those
    for names. A name read here is used only while the player isn't in memory, and only if it is
    still on the leaderboard (see player_name()). If the database can't be reached, we keep
    trying every 30 seconds.
    """
    while True:
        try:
            since = time.time() - config.HOUR_SECONDS - 60  # a drop takes well under a minute, so this has every round that landed in the hour
            iso = datetime.datetime.fromtimestamp(since, datetime.timezone.utc).isoformat()
            rows = await db.read_all("started_at,frames,bucket,buys", table="/rounds", order="started_at", where={"started_at": f"gte.{iso}"})
            by_round = []
            for row in rows:
                started_at = datetime.datetime.fromisoformat(row["started_at"]).timestamp()
                by_round.append((started_at + row["frames"] * physics.FRAME_SECONDS, round(started_at, 3), round_results(row)))
            keys = {key for _, _, results in by_round for key in results}
            ids = {row["key"]: row["id"] for row in await read_in("/player_keys", "key", keys, "key,id")}
            names = {row["id"]: row["name"] for row in await read_in("/players", "id", set(ids.values()), "id,name")}
        except (httpx.HTTPError, ValueError, KeyError) as error:
            print("Could not load the last hour's rounds, trying again in 30 seconds:", repr(error))
            await asyncio.sleep(30)
            continue
        for player_id, name in names.items():
            state.hour_names.setdefault(player_id, name)
        merge_results([
            (landed_at, started_at, ids[key], profit)
            for landed_at, started_at, results in by_round
            for key, profit in results.items() if key in ids
        ])
        print(f"Loaded the last hour's rounds: {len(by_round)} rounds, {len(names)} named players.")
        publish_leaderboard()
        return


def add_up_last_hour(now=None):
    """Drop the results from rounds that landed over HOUR_SECONDS ago, and add up the rest
    into hour_profit. A few thousand results an hour, so adding them up afresh is quick."""
    cutoff = (time.time() if now is None else now) - config.HOUR_SECONDS
    while state.recent_results and state.recent_results[0][0] <= cutoff:
        state.recent_results.popleft()
    totals = collections.defaultdict(float)
    for _, _, player_id, profit in state.recent_results:
        totals[player_id] += profit
    state.hour_profit = {player_id: round(profit, 2) for player_id, profit in totals.items()}


def player_name(player_id):
    """A player's name for the last hour's leaderboard, or None for a guest. A player in memory
    has their name there. Otherwise it is the one load_last_hour() read, if that is still on the
    leaderboard: if it isn't, the player has been renamed since, and the old name mustn't show."""
    player = state.players.get(player_id)
    if player and player["loaded"]:
        return player["name"]
    name = state.hour_names.get(player_id)
    return name if name in state.named_points else None


def rank_last_hour():
    """The top LEADERBOARD_SIZE named players by what they made in the last hour, most first,
    as [{"name": ..., "points": profit}], or None if fewer than HOUR_MIN_PLAYERS named players
    played in it. Players who made the same are ranked by name, as on the other leaderboard."""
    add_up_last_hour()
    hour = []
    for player_id, profit in state.hour_profit.items():
        name = player_name(player_id)
        if name:
            hour.append({"name": name, "points": profit})
    if len(hour) < config.HOUR_MIN_PLAYERS:
        return None
    hour.sort(key=lambda row: (-row["points"], row["name"]))
    return hour[:config.LEADERBOARD_SIZE]


def publish_leaderboard():
    """Rank the named players, most points first, and send each page its leaderboard.
    Players with the same points are ranked by name, so the order never shuffles."""
    ranking = [{"name": name, "points": points} for name, points in state.named_points.items()]
    ranking.sort(key=lambda row: (-row["points"], row["name"]))
    state.game["ranking"] = ranking
    state.game["positions"] = {row["name"]: i for i, row in enumerate(ranking)}
    state.game["minus_points"] = [-row["points"] for row in ranking]  # ascending, for finding where a guest fits
    state.game["hour_top"] = rank_last_hour()
    for queue, player_id in state.streams.items():
        streams.send(queue, leaderboard_message(state.players[player_id], player_id))


def last_hour_rows(player, player_id):
    """The last hour's top LEADERBOARD_SIZE as this player sees it, or None if fewer than
    HOUR_MIN_PLAYERS named players played in it. Only the top is shown, never the rows around the player. A guest who
    played in the last hour and made enough to be in it is slotted in, after anyone who made
    the same, as on the other leaderboard, and the bottom row drops off, just for them."""
    top = state.game["hour_top"]
    if top is None:
        return None
    rows = list(top)
    if not player["name"] and player_id in state.hour_profit:
        mine = {"name": None, "points": state.hour_profit[player_id]}
        at = next((i for i, row in enumerate(rows) if row["points"] < mine["points"]), len(rows))
        rows = (rows[:at] + [mine] + rows[at:])[:config.LEADERBOARD_SIZE]
    # Names are unique, and the only row without one is this guest's own.
    return [{"rank": i + 1, **row, **({"me": True} if row["name"] == player["name"] else {})} for i, row in enumerate(rows)]


def leaderboard_message(player, player_id):
    """The leaderboard as one player sees it: the top LEADERBOARD_SIZE players and, if this
    player is ranked below them, the NEIGHBORS players either side of them as well.
    Every row carries its rank, counting from 1, and the player's own row is marked "me".
    "hour" is the last hour's leaderboard (see last_hour_rows()), or None.

    Everyone is ranked, named or not. A guest (or a named player not in the ranking yet) is
    slotted in where their points would put them, after anyone with the same points, and
    the players below them move down one, just for them. Other guests are never shown.
    """
    ranking = state.game["ranking"]
    my_position = state.game["positions"].get(player["name"])
    slotted_in = my_position is None
    if slotted_in:
        my_position = bisect.bisect_right(state.game["minus_points"], -player["points"])
        mine = {"name": player["name"], "points": player["points"]}
    total = len(ranking) + slotted_in

    def row(i):
        """The row at index i of the ranking as this player sees it."""
        if slotted_in and i == my_position:
            entry = mine
        else:
            entry = ranking[i - 1 if slotted_in and i > my_position else i]
        return {"rank": i + 1, **entry, **({"me": True} if i == my_position else {})}

    def rows(start, end):
        return [row(i) for i in range(start, min(end, total))]

    around_me = []
    if my_position >= config.LEADERBOARD_SIZE:
        around_me = rows(max(config.LEADERBOARD_SIZE, my_position - config.NEIGHBORS), my_position + config.NEIGHBORS + 1)
    return streams.sse("leaderboard", {"top": rows(0, config.LEADERBOARD_SIZE), "around_me": around_me, "hour": last_hour_rows(player, player_id)})

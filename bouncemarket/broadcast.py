"""The public messages every page is sent: the "game" message, with the state of the game and,
while the ball is falling, its next positions, and between two of those the small "price"
message, whenever a batch of buys has moved the price. The same loop clears the batches.
"""
import asyncio
import random
import secrets
import time

from bouncemarket import config, market, state, streams

# The order pages are sent each broadcast in. Shuffling a thousand pages ten times a second
# with the operating system's randomness takes milliseconds each time, during which the game
# waits, so this is a Mersenne Twister, but its own, seeded from the operating system's
# randomness and used for nothing else: the order is never shown to anyone, and nothing about
# the ball could be learned from it.
send_order_random = random.Random(secrets.randbits(256))


def rounded(position):
    """A ball position rounded to POSITION_DECIMALS places, to keep messages short."""
    if config.POSITION_DECIMALS == 0:
        return [round(position[0]), round(position[1])]  # whole numbers, sent without a ".0"
    return [round(position[0], config.POSITION_DECIMALS), round(position[1], config.POSITION_DECIMALS)]


def public_state():
    """The state of the game that every page is sent, without the ball: the "game" message
    is this and, while the ball is falling, its next positions (see broadcast())."""
    message = {
        "dropping": state.game["dropping"],
        "seconds_to_drop": max(0, state.game["drops_at"] - time.time()),
        "prices": market.prices(),
        "costs": market.costs(),  # what the buy buttons show: what a share alone in the next batch would be charged
        "betting_open": market.betting_open(),
        "online": len(state.streams),
        "last_bucket": state.game["last_bucket"],
    }
    if state.game["update_at"] is not None:
        # Seconds until the announced update, which the page counts down on its own clock.
        message["update_in"] = max(0, round(state.game["update_at"] - time.time()))
    return message


def catch_up():
    """The "game" message for a page that has just connected: the game as it stands and, if the
    ball is falling, the positions from where it is now up to the last one everyone else has
    been sent. broadcast() only ever sends each position once, so without this a page that
    connects during a drop would be missing a stretch of the path: a page just opened would
    show no ball for a moment, and a page whose stream was cut and came back, as every page's
    is when the game moves to a new server, would see the ball freeze and jump. No position is
    sent here that hasn't gone to every other page already."""
    message = public_state()
    if state.game["dropping"]:
        frame = market.current_frame()
        start = min(frame, state.game["sent_frames"])
        message["frame"] = frame
        message["first_position"] = start
        message["positions"] = [rounded(position) for position in state.game["path"][start:state.game["sent_frames"]]]
    return streams.sse("game", message)


def parting_message():
    """The last "game" message the old server sends before it ends the streams: the ball's next
    RECONNECT_AHEAD_FRAMES positions, so that on every page the ball keeps falling while the
    browser connects to the new server. The new server sends these positions again; a page
    takes no harm from getting one twice.

    While betting is open this keeps to what broadcast() lets a page see, so a handover never
    shows anyone more of the path than they could have had without one. The end of the path
    before the close, past the furthest broadcast() sends early on, only ever goes out
    BUFFER_FRAMES ahead, and nothing past the last row goes out at all. So for a handover in
    the last second or so before the close, a page gets less than it needs to cover the wait,
    and the ball may stand still for a moment until it has connected to the new server."""
    message = public_state()
    if state.game["dropping"]:
        frame = market.current_frame()
        end = min(frame + config.RECONNECT_AHEAD_FRAMES + 1, len(state.game["path"]))
        if market.betting_open(frame):
            sent_early = state.game["close_frame"] - config.FINAL_STRETCH_FRAMES + config.EARLY_AHEAD_FRAMES
            end = min(end, max(frame + config.BUFFER_FRAMES + 1, sent_early), state.game["close_frame"] + config.BUFFER_FRAMES)
        start = min(state.game["sent_frames"], end)
        message["frame"] = frame
        message["first_position"] = start
        message["positions"] = [rounded(position) for position in state.game["path"][start:end]]
    return streams.sse("game", message)


def price_message(quote):
    """The "price" message: [frame, the left side's price, what the left buy button shows, what
    the right one shows], from quote, (prices, costs). The frame is the one every batch has
    been cleared up to: every buy that arrived before it is in this price, and none that
    arrived at it or after. The right side's price is 1 minus the left's. It says what a "game"
    message says of the price, in a fifth of the bytes, as it goes to every page up to 10 times
    a second."""
    prices, costs = quote
    return streams.sse("price", [state.game["cleared_frame"], prices["left"], costs["left"], costs["right"]])


async def broadcast():
    """Clear each batch of buys when its time is up, and send every page the public state of
    the game: up to 10 times a second, but only as often as needed.

    While the ball is falling this wakes at the end of every batch (BATCH_FRAMES, a tenth of a
    second), clears it (see clear_due()), and if that moved the price, tells every page at
    once: in the "game" message if one is due, and otherwise in a "price" message, which
    carries only the price. So a move in the price is in everyone's hands, all at the same
    moment, before any buy can be cleared against it: the batch that follows lasts a tenth of a
    second more, long enough to be sent the price and answer it. (Betting closes at the end of
    a batch, so there is no shorter one.) The batch's own buyers are answered after that.

    The message is built once and the same text goes to everyone. While the ball is falling
    it carries the next positions on the path, ahead of time. The page plays them back on its
    own clock, so it always has some in hand and the ball moves smoothly even when the
    network delivers messages unevenly.

    The pages are sent it in a new random order every time. Each page's stream is written in
    the order its message was queued, and with a thousand pages open the last is written a
    noticeable moment after the first. In a fixed order, the page that connected first would
    always hear first, and a script that kept its stream open would always be a step ahead of
    everyone else. During a drop each broadcast, "game" or "price", is also numbered, and its
    timing kept for the round log (see pack_timing()).

    Most of the cost of a big game is these messages, so we send as few as we can:
    - Early in the drop, positions go out EARLY_AHEAD_FRAMES ahead, about twice a second.
    - For the last FINAL_STRETCH_FRAMES before betting closes, and until the ball lands, they go
      out only BUFFER_FRAMES ahead, every broadcast. Betting closes BUFFER_FRAMES before the ball
      passes the last row, so no page is ever sent the ball's side of the divider while it can still bet.
    - Between drops, once a second, just for the countdown and the price.
    - Straight away whenever a drop starts or the ball lands.
    - The "price" message, in between, only when a batch has changed a price or what a buy
      button shows.
    """
    ticks_since_sent = 0
    was_dropping = None
    sent_quote = None  # the prices and costs every page was last sent
    while True:
        await asyncio.sleep(market.seconds_to_next_batch() if state.game["dropping"] else 1 / config.BROADCASTS_PER_SECOND)
        if state.game["role"] == "retired":
            return  # the game has been handed to a new server, which sends these now
        cleared = market.clear_due()
        try:
            ticks_since_sent += 1
            dropping = state.game["dropping"]
            if dropping:
                frame = market.current_frame()
                final_stretch = frame >= state.game["close_frame"] - config.FINAL_STRETCH_FRAMES
                ahead = config.BUFFER_FRAMES if final_stretch else config.EARLY_AHEAD_FRAMES
                # Early on, send only when the pages would otherwise have less than BUFFER_FRAMES in hand by the next broadcast.
                running_low = state.game["sent_frames"] <= frame + config.BUFFER_FRAMES + config.FRAMES_PER_BROADCAST
                due = final_stretch or running_low
            else:
                due = ticks_since_sent >= config.BROADCASTS_PER_SECOND
            quote = (market.prices(), market.costs())
            if not due and dropping == was_dropping:
                if not dropping or quote == sent_quote:
                    continue
                text = price_message(quote)  # a batch moved the price, and no "game" message is due
            else:
                ticks_since_sent = 0
                text = game_message(dropping, frame if dropping else None, ahead if dropping else None)
            was_dropping = dropping
            sent_quote = quote

            tag = None
            queues = list(state.streams)
            send_order_random.shuffle(queues)
            if dropping:
                tag = (state.game["started_at"], len(state.game["broadcasts"]))
                state.game["broadcasts"].append([time.time() - state.game["started_at"], None, None, len(queues), 0])
            for queue in queues:
                streams.send(queue, text, tag)
        finally:
            # Only now are the batch's buyers answered, whatever was or wasn't sent: what each
            # was charged says what the batch did to the price, and every page's message with
            # the new price is ahead of it in the queue.
            market.tell(cleared)


def game_message(dropping, frame, ahead):
    """The "game" message broadcast() sends: the state of the game and, while the ball is
    falling, the positions the pages don't have yet, up to ahead frames past frame."""
    path = state.game["path"]
    message = public_state()
    if dropping:
        # The positions the pages don't have yet, and the frame number of the first of them.
        # Never past close_frame + BUFFER_FRAMES (the last row) while betting is open, however early it is.
        end = min(frame + ahead + 1, len(path))
        if market.betting_open():
            end = min(end, state.game["close_frame"] + config.BUFFER_FRAMES)
        start = min(state.game["sent_frames"], end)
        message["frame"] = frame
        message["first_position"] = start
        message["positions"] = [rounded(position) for position in path[start:end]]
        state.game["sent_frames"] = max(state.game["sent_frames"], end)
    return streams.sse("game", message)

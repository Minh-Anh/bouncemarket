"""What a share costs: a logarithmic market maker, where only the difference between the shares
bought on each side counts, and every buy is charged the moment it arrives (costs_for_net()).
Change it, and RULES_VERSION (in this package's __init__.py) with it.

Rules version 5 cleared buys in batches instead, every share in a batch at one price (see
batch_costs()). The game no longer does; batch_of() to batches() are kept so the analysis can
still read back the rounds played that way.
"""
import math

PRICE_SOFTNESS = 7  # how many more shares one side needs than the other for its price to reach 0.73 (see prices_for()); higher makes each share move the price less
BATCH_FRAMES = 6  # how many frames long a batch was under rules version 5: 10 a second


def left_chance(net):
    """The chance the market gives the left when net more shares have been bought on it than on
    the right: 0.5 with none, along a logistic curve. Unrounded; the prices and costs below are
    made from it. However far ahead one side is, it never gets too big to work out."""
    steps = max(-700.0, min(700.0, net / PRICE_SOFTNESS))  # far past where the price is 0.01 or 0.99, and exp() manages no more
    return 1 / (1 + math.exp(-steps))


def prices_for(left, right):
    """What one share on each side costs once this many shares have been bought on each side,
    by players and the counterparty. A share pays 1 point if its side wins. See prices_for_net()."""
    return prices_for_net(left - right)


def prices_for_net(net):
    """What one share on each side costs when net more shares have been bought on the left than
    on the right (fewer, if net is below 0).

    Only the difference counts, as in a real market, where buying one side is the same as
    someone selling it to you: a buy on the left and a buy on the right cancel out. So a share
    moves the price as much at the end of a round as at the start, however much has been bought
    before. The two sides start at 0.50, and a side PRICE_SOFTNESS shares ahead costs 0.73, one
    twice that far ahead 0.88 (a logistic curve, the one prediction-market makers use). The two
    prices always add up to 1.
    """
    left_price = min(0.99, max(0.01, round(left_chance(net), 2)))  # never free, and never a sure loss
    return {"left": left_price, "right": round(1 - left_price, 2)}


def costs_for(left, right):
    """What buying the next share on each side is charged, once this many shares have been bought
    on each side. See costs_for_net()."""
    return costs_for_net(left - right)


def costs_for_net(net):
    """What buying the next share on each side is charged, when net more shares have been bought
    on the left than on the right.

    A buy moves the price, so the share is charged the average of the price along that move,
    not the price before it: the cost a logarithmic market maker charges, PRICE_SOFTNESS * ln(1 - p
    + p * e^(1 / PRICE_SOFTNESS)) for a side whose price is p. Charging the price before the move
    gave away half a price step on every share, and made a Left share and then a Right share cost
    less than the 1 point the pair is sure to pay.

    At this cost, buying both sides gains nothing. Equal shares on both sides bring the price back
    where it started, so the buys pair off: a Left buy at some net with a Right buy back from one
    above it. The two exact costs add up to exactly 1, and rounded to the cent they still do, as one
    is 1 minus the other. So any set of buys that's sure to pay costs exactly what it pays, and
    rounding to the nearest cent, not up, keeps the house from taking a cut. At 0.50 a side, a
    share costs 0.52.

    A share can cost as much as 1.00, once its side is 37 shares ahead (at a PRICE_SOFTNESS of
    7): it then pays back at most what it cost, so a ball that is plainly going one way is worth
    nothing more to buy. Until rules version 4 the most was 0.99, and since every share past that
    point still cost 0.99, players bought thousands a round of a side that nearly always won, a
    cent at a time. Now their own buys carry the price to 1.00 within a few shares. The least is
    still 0.01, so no share is ever free: a free share would be worth buying however unlikely.
    Past 37 ahead, that puts a pair of opposite buys a cent over the 1 point they pay.
    """
    chance = left_chance(net)
    step = math.exp(1 / PRICE_SOFTNESS)

    def cost(chance):
        exact = PRICE_SOFTNESS * math.log(1 - chance + chance * step)
        return min(1.0, max(0.01, round(exact, 2)))  # never free

    return {"left": cost(chance), "right": cost(1 - chance)}


def batch_of(frame):
    """Which batch a buy made at this frame is cleared in, counting from 0 at the drop."""
    return frame // BATCH_FRAMES


def cleared_at(batch, close_frame):
    """The frame a batch is cleared at: when its BATCH_FRAMES are up, or when betting closes if
    that comes first."""
    return min((batch + 1) * BATCH_FRAMES, close_frame)


def batch_costs(net, left, right):
    """What every share in a batch is charged, when net more shares had been bought on the left
    than on the right before it, and the batch buys this many on each side, by players and the
    counterparty together.

    The buys in a batch all count as made at the same moment, so nobody in it is ahead of anyone
    else, and each side is charged one price. Opposite buys cancel out first, as they do in the
    price: a Left share and a Right share bought together are each other's seller, at the price
    as it stood before the batch, and move nothing. So:

    - The side with fewer buys is charged the price as it stood, whatever the other side did.
      So is each side, if they bought the same. That is the price of prices_for_net(), except
      that a side 38 or more shares ahead is charged 1.00, where its price shows 0.99: like
      costs_for_net(), which charges 1.00 from 37 ahead, it never lets a share that is all but
      sure to win be had for less than it pays.
    - The side with more buys moved the price, by the shares it bought beyond the other side's.
      It is charged the price as it stood for as many shares as the other side bought, and for
      the rest what they would have cost bought one after another (costs_for_net(), share by
      share), all shared equally over its shares, and rounded up to the cent.

    So one share alone in a batch costs what costs_for_net() says, and a batch never costs its
    buyers less than the same shares bought one after another, and under a cent a share more:
    the odd part of a cent that an equal share leaves over, which the house keeps. Rounded to
    the nearest cent instead, a batch could cost a little less than its shares one by one, and
    buying in batches of the right sizes and selling back (buying the other side) was sure to
    make a little every time.

    What changes is who pays what. A buy no longer gets a better price for arriving a few
    thousandths of a second before another. And nobody gains by a push they knew was coming:
    bought against in the same batch, it is at the price as it stood, which the push hasn't
    moved; in a later batch, it is after everyone has been sent the new price, at one price for
    all who answer it.

    Never under 0.01 or over 1.00, as in costs_for_net().
    """
    limited = lambda cost: min(1.0, max(0.01, cost))  # never free
    left_standing = round(left_chance(net), 2)
    standing = {"left": limited(left_standing), "right": limited(round(1 - left_standing, 2))}
    if left == right:
        return standing
    more, fewer = ("left", "right") if left > right else ("right", "left")
    shares, matched = max(left, right), min(left, right)
    cents = matched * round(standing[more] * 100) + move_cents(net if more == "left" else -net, shares - matched)
    return {more: limited(-(-cents // shares) / 100), fewer: standing[fewer]}  # -(-a // b) rounds a / b up


def move_cents(ahead, shares):
    """What this many shares cost bought one after another, in cents, on a side that is ahead
    shares ahead of the other before the first (behind, if below 0): costs_for_net() added up.
    However many there are, only the few around the middle of the curve need working out: a
    side 40 or more ahead costs 1.00 a share, and one 45 or more behind costs 0.01."""
    cheap = min(shares, max(0, -45 - ahead))  # the shares bought while still 45 or more behind
    cents, at = cheap, ahead + cheap
    while at < ahead + shares and at < 40:
        cents += round(costs_for_net(at)["left"] * 100)  # the curve is the same for both sides
        at += 1
    return cents + (ahead + shares - at) * 100


def batches(buys, close_frame):
    """A round's batches, in order, from every buy in it as (frame, side), players' and the
    counterparty's together, in any order: for each batch anything was bought in, a dict of
    "batch" (its number), "frame" (the frame it was cleared at), "net" (how far ahead the left was
    before it), "left" and "right" (the shares it bought on each side) and "costs" (what each
    share was charged, see batch_costs()). The analysis works the prices of a round played by
    rules version 5 out again from this."""
    counts = {}
    for frame, side in buys:
        counts.setdefault(batch_of(frame), {"left": 0, "right": 0})[side] += 1
    out, net = [], 0
    for batch in sorted(counts):
        left, right = counts[batch]["left"], counts[batch]["right"]
        out.append({"batch": batch, "frame": cleared_at(batch, close_frame), "net": net, "left": left, "right": right, "costs": batch_costs(net, left, right)})
        net += left - right
    return out

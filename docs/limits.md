# Limits

What stops one computer slowing the game for everyone, or turning free points into real ones. The code is in `bouncemarket/limits.py`, in `buy()` and `reset_points()` in `bouncemarket/web/play.py`, and for batches in `bouncemarket/market.py`.

## Limits on open pages

Every open page holds a stream, and every broadcast is written to every stream, so one computer opening thousands of streams slows the game for everyone. Two limits stop that, both settable as environment variables on the host:

| Variable | Default | |
| --- | --- | --- |
| `MAX_STREAMS_PER_ADDRESS` | 20 | The most pages open from one internet address. A household, an office or a classroom shares one address, so it isn't small. A page past the limit gets `429`. `0` turns it off. |
| `MAX_STREAMS` | 1500 | The most pages open at once. Past it a new page gets `503`, and the players already in keep a quick game. Set it to what the server can carry. |

A page that is turned away says so, and asks again by itself every 10 to 20 seconds until there is room.

The server never sees a visitor's address directly, as every connection reaches it from Render's proxy. It reads the address from the `CF-Connecting-IP` header, which Cloudflare (in front of every Render service) sets and a visitor can't forge, and failing that from the first address in `X-Forwarded-For`, which a visitor can forge. An IPv6 address counts as its network (the first half, a /64). With neither header, as on your own computer, pages aren't counted against an address, only against `MAX_STREAMS`.

Once a minute, if anyone was turned away or one address holds many pages, the server says so in the log:

`1203 pages open from 961 addresses (the limits are 1500, and 20 from one address). Most from one address: 203.0.113.7 has 20. Turned away 2950 connections from 3 addresses in the last 60 seconds: 2948 from 203.0.113.7, ...`

A few addresses turned away thousands of times is one person's script. If the line says many pages "came with no address", the headers aren't what the server expects and the limit per address isn't working. The limits are per address, so they don't stop a flood from thousands of different addresses: that needs a filter in front of the server, such as Cloudflare's rate limiting.

## Limits on resets and buys

Every player starts with 10 points, and can reset to 10 whenever they hold no shares. In 1,200 rounds on 28 November 2026, 24 guests spent their 10 points every round, each on 10 shares bought at once, early and on either side, paying 0.75 to 0.85 for shares that won less than half the time, and reset to 10 between rounds. Together they lost 26.5 points a round, about six times what the market maker gives away. Three players made all their profit taking the other side of those bursts, within a few hundredths of a second: before any broadcast could have shown them the burst, and almost never after anyone else's of the same size. Whether one person ran both sides, or the three watched the price some faster way and the guests were someone's careless script, free points were being turned into real ones.

Four limits make that slow and costly, all settable as environment variables on the host, and `0` turns each off:

| Variable | Default | |
| --- | --- | --- |
| `MAX_BUYS_PER_ADDRESS` | 20 | The most buys in any one second from all the players at one internet address together, on top of each player's own 10 (`MAX_BUYS_PER_SECOND`). Past it a buy gets `429`. A household, an office or a classroom shares one address; 20 is two people clicking as fast as anyone can. |
| `RESET_COOLDOWN_SECONDS` | 600 | How long a player waits after a reset before they can reset again. A refused reset says how many minutes are left. |
| `MAX_RESETS_PER_ADDRESS` | 6 | The most resets in any hour from all the players at one internet address together. |
| `MAX_NEW_GUESTS_PER_ADDRESS` | 20 | The most new guests in any hour from one internet address. A new browser is a new guest with 10 points, so without it one person could make as many as they liked. A page past the limit gets `429`, says so, and keeps trying, as one past the [limit on open pages](#limits-on-open-pages) does. Players the server already knows, and players with a saved name, aren't counted. |

The address is worked out as for the [limits on open pages](#limits-on-open-pages), and with none to go by (as on your own computer) only the limits for each player apply. A player's last reset goes with them when the game moves to a new server; the counts for each address start afresh.

Someone with many internet addresses can still get round all four, but each address then brings only so many free points an hour.

## Buys cleared in batches

On 29 November 2026 free points were still being turned into real ones, as fast as the limits above let them be made. Guests, a few hundred over an afternoon, each bought a burst of shares on one side at no particular moment, and one player bought the other side a few thousandths of a second later, nearly every time before any broadcast could have shown the move. The guests' 10 free points each ended up, almost to the point, in that player's balance.

With every buy charged the moment it arrived, what a push cost was exactly what buying it back gained, so whoever knew a push was coming collected it. From 0.50 a side, 5 Right cost 0.52, 0.55, 0.59, 0.62 and 0.66, 2.94 points; 5 Left straight after, back to 0.50, cost 0.34, 0.38, 0.41, 0.45 and 0.48, 2.06. On an even chance each set of five is worth 2.50, so 0.44 points went from one to the other, and only someone who knew the push was coming could be sure to be first.

Since rules version 5, buys are cleared in batches of a tenth of a second, every share on a side in a batch at one price (see [How to play](how-to-play.md)):

- If the push and the answer are in the same batch, buying against the push gets the price as it stood before the batch, which the push hasn't moved: there is nothing in it. 5 Right and 5 Left in one batch cost 0.50 each, and nothing changes hands. 5 Right and 1 Left cost 0.56 for each Right share and 0.50 for the Left one. Charging the Left share 1 minus the average price along the push's move, 0.43 (1 minus 0.57), would have given it a better price than the one showing, paid for by the push, so an account that knew the push was coming would still have collected a share of it.
- If the push is in one batch and the answer in the next, the push has been sent to every page first, at the same moment, and everyone who answers in that batch shares one price. 5 Right alone cost 0.59 each. One player answering with 5 Left in the next batch pays 0.42 each; two players answering with 5 each, 10 Left between them, pay 0.50 each, and neither gains.

It also means that answering a broadcast 10 ms before another player no longer gets a better price than theirs if both are in the same batch. Being in the earlier batch still does.

What batches don't change: a push still pays the whole cost of its move, and free points can still be lost to other players, just not handed to a chosen one ahead of everyone else. A push that only one player answers still goes to that player, as above. The limits above still count each buy as it arrives, so one player can put up to 10 buys (`MAX_BUYS_PER_SECOND`) in one batch, and a reset is refused while the player has a buy waiting for its batch, as it is while they hold shares.

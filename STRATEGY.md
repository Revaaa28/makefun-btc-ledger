# Strategy — Dip-and-Guard

## What the bot is playing

The score is `final BTC × (worst equity drawdown ratio over the whole window)`.
The drawdown multiplier is sampled at step closes and **never heals**: one deep
mid-window dip permanently taxes the final score, even if the money is made
back. So the bot's first job is to never be caught holding a large position
through a broad decline, and its second job is to harvest the tape's frequent
sharp corrections in assets that are otherwise trending up against BTC.

## Ledger replica

The bot keeps an exact replica of the engine's ledger — cash, per-asset
quantities, and pending orders — reconstructed from the candle stream alone.
Pending fills are matched by their decision timestamp and priced at the fill
candle's open with the 0.3% fee, exactly as the engine does (including the
shared-cash rejection rule for buys and the locked quantity for sells). Every
sizing decision is checked against this replica, so the bot never orders a buy
the engine would reject for lack of cash.

## Entries — fresh dips only, and only in a healthy market

Per asset, the bot tracks the trailing peak close over the last 96 closes. A
buy signal needs **all** of the following:

- **Dip:** the close is at least 3% below that trailing peak.
- **Fresh peak:** the peak itself was set within the last 40 steps. A dip from
  a stale peak is a slow bleed in a downtrend, not a correction — the bot
  ignores it.
- **Market breadth:** the median return of ETH/SOL/RAY since the window opened
  is at least −1%. If the whole market is below water, dips are falling knives
  and the bot stands aside.
- **Re-armed:** after any exit in an asset, the dip must first clear (price
  recovers above the trigger) before the asset can be bought again, so one
  position is never averaged into a continuing slide.

A buy spends 100% of total holdings (subject to the engine's cash cap,
replicated internally), one asset at a time.

## Exits

- **Target:** sell everything once the close reaches the entry fill price
  + 4%.
- **Hard stop:** sell everything if the close falls 6% below the entry fill.
- **End exit:** from three steps before the end onward, sell whatever is
  still open, re-issuing the sale on every line until the position is
  confirmed flat, so the exit fills before the final step instead of taking
  the forced-sale fee dip at the final equity point.

## Candle gaps — exits are retried, never assumed

The engine kills a pending order outright if the asset has no candle at the
step where it would fill (`no_candle`); the order is not deferred to the next
candle. A one-shot exit decided just before such a gap therefore leaves the
position open without any error surfacing. The bot treats every exit as
unconfirmed until its own ledger replica shows the fill: the end exit is
issued one step earlier than the last possible decision and re-issued on
every subsequent line while the position is open, and if the guaranteed
trade's exit order dies on a gap, that exit is latched — the bot keeps
selling on every following line until the fallback position is flat, even if
the price has slipped back below its exit target in the meantime.

## Equity guard

The bot tracks total equity at every line and its running peak. If equity ever
falls to 5% below that peak, it sells everything and locks out trading for the
rest of the window. The threshold is deliberately loose — it is crash
insurance, not a trading signal — and it caps the worst-case damage the
never-healing drawdown multiplier can do.

## Guaranteed trade

At least one filled trade is required for prize eligibility. If nothing has
filled by step 200, the bot buys 20% of the asset with the strongest trailing
16-step return and exits it at +1% (or at the end exit). This keeps the entry
eligible on flat or hostile tapes while risking only a small, tightly-exited
position.

## Determinism

Integer arithmetic only; no randomness, no wall clock, no network, no
environment dependence. Two runs over the same candle stream produce
byte-identical decision streams.

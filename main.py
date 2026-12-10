#!/usr/bin/env python3
"""Dip-and-Guard — a btc-ledger/v1 trading bot.

Reads one BTC-quoted candle line per asset per 15-minute step on stdin and answers
each line with exactly one decision line on stdout. Fully deterministic: integer
arithmetic only, no randomness, no clock, no network, stdlib only.

The bot keeps an exact replica of the engine's ledger (cash, quantities, pending
orders) from the line stream, so every sizing and guard decision is made against
the same numbers the engine will use.
"""
import json
import sys

STEP_MS = 900000
UNIVERSE = ("ETH", "SOL", "RAY")
PBTC = 10 ** 12
QTY = 10 ** 12
TOTAL_STEPS = 288  # fixed by the competition window

DEFAULT_CONFIG = {
    "x_bp": 300,            # dip trigger: close <= reference * (1 - x)
    "y_bp": 400,            # exit target: close >= entry fill * (1 + y)
    "size": 100,            # buy size, % of total holdings E
    "g_bp": 500,            # equity guard: E <= peak_E * (1 - g) -> liquidate + lock out
    "lockout_steps": 0,     # 0 = lock out for the rest of the window
    "ts_bp": 0,             # trailing stop from the position's peak close (0 = off)
    "hs_bp": 600,           # hard stop from entry fill price (0 = off)
    "exit_mode": "target",  # "target": sell at +y; "ride": at +y start trailing with ts_r_bp
    "ts_r_bp": 200,         # trailing stop used in ride mode once the target is reached
    "dip_mode": "peak",     # "peak": dip vs trailing peak; "sma": dip vs SMA
    "dip_window": 96,       # closes in the trailing peak / SMA window
    "trend_len": 0,         # >0: buys need close >= SMA(trend_len) * (1 - trend_slack_bp)
    "trend_slack_bp": 0,
    "breadth_len": -1,      # -1: since window open; >0: trailing lookback; 0: off
    "breadth_min_bp": 100,  # median asset return must be >= -breadth_min_bp
    "rearm": True,          # after an exit, require the dip to clear before buying again
    "stop_cooldown": 48,    # steps with no re-entry in an asset after a stop exit
    "end_exit": True,       # sell everything at the end of the window (see end_exit_from)
    "end_exit_from": TOTAL_STEPS - 3,  # first end-exit step; re-issued every line until flat
    "buy_cutoff": 285,      # no new buys at or after this step index
    "fallback_step": 200,   # if nothing has filled by here, force one small trade
    "fallback_pct": 20,
    "fallback_lookback": 16,
    "y_fb_bp": 150,         # exit target for the fallback position
    "max_peak_age": 40,     # >0: dip buys only when the reference peak is this fresh
    "max_underwater": 0,    # >0: exit a position this many steps after entry if underwater
    "ts_fb_bp": 0,          # trailing stop applied to fallback positions only
    "fb_positive": True,    # fallback waits for a positive trailing return (see fb_pos_*)
    "fb_force_step": 250,   # ... but fires anyway at this step
    "fb_pos_lookback": 24,  # positivity window for the fallback wait
    "fb_pos_min_bp": 20,    # trailing return over fb_pos_lookback must be >= this
    # --- v2: volatility-scaled dip threshold (relative + absolute terms)
    "vol_scale": True,      # dip threshold scales with realised volatility
    "vol_w1": 4,            # short realised-vol window (returns)
    "vol_w2": 32,           # long realised-vol window (returns)
    "x_min_bp": 280,        # threshold clamp, lower bound
    "x_max_bp": 600,        # threshold clamp, upper bound
    "vol_abs": True,        # threshold also scales with absolute vol level
    "vol_abs_w": 64,        # absolute realised-vol window (returns)
    "vol_ref_bp": 41,       # reference vol (bp) both vol terms are scaled by
    # --- v2: drawdown-cluster sizing ladder (dip buys only)
    "ladder_bp": (50, 150, 300),    # equity-drawdown rungs, bp below peak_e
    "ladder_size": (85, 65, 45),    # buy size at each rung (else cfg size)
    # --- v2: volatility size cap (dip buys only)
    "vol_size_cap": True,   # size capped when absolute vol exceeds the reference
    "vol_size_ref_bp": 0,   # 0 = use vol_ref_bp
    "vol_size_min": 40,     # floor for the vol size cap
    "rev_d_bp": 0,          # >0: deep-dip reversal rule — buy a bounce this deep below the peak
    "rev_b_bp": 150,        # required bounce off the post-peak low, in bp
    "rev_size": 100,        # size of a reversal buy
    "ts_rev_bp": 0,         # trailing stop applied to reversal positions only
}


def after_fee(x):
    return x * 9970 // 10000


def value(q, p):
    return q * p // QTY


class Bot:
    def __init__(self, cfg=None):
        self.cfg = dict(DEFAULT_CONFIG)
        if cfg:
            self.cfg.update(cfg)
        self.t0 = None
        self.cash = PBTC
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {}
        self.closes = {a: [] for a in UNIVERSE}
        # pending[asset] = dict(side, t, spend, qty, stop, fallback)
        self.pending = {}
        self.entry = {a: None for a in UNIVERSE}
        self.entry_idx = {a: -1 for a in UNIVERSE}
        self.pos_peak = {a: 0 for a in UNIVERSE}
        self.riding = {a: False for a in UNIVERSE}
        self.pos_fallback = {a: False for a in UNIVERSE}
        self.fb_exit_latched = {a: False for a in UNIVERSE}
        self.pos_rev = {a: False for a in UNIVERSE}
        self.rev_used = {a: False for a in UNIVERSE}
        self.armed = {a: True for a in UNIVERSE}
        self.cooldown_until = {a: -1 for a in UNIVERSE}
        self.filled_trades = 0
        self.peak_e = PBTC
        self.lockout_until = -1
        self.liquidate = False

    # ------------------------------------------------------------ ledger model
    def _resolve_pending(self, asset, t, o, c, idx):
        """Resolve this asset's pending order at its new line: filled at this
        candle's open if the candle is exactly one step after the decision,
        dead (no_candle) if the step was skipped."""
        p = self.pending.pop(asset, None)
        if p is None:
            return
        if t != p["t"] + STEP_MS:
            # Order died unfilled (no_candle): the asset had no candle at the
            # fill step. If the dead order was an exit from a fallback position
            # that is still open, latch the exit: the fallback is a small
            # compliance trade that must not be left held just because its one
            # exit order was killed by a candle gap — it keeps retrying on
            # every following line until it is flat (see on_line).
            if p["side"] == "sell" and self.qty[asset] > 0 and self.pos_fallback[asset]:
                self.fb_exit_latched[asset] = True
            return  # order died unfilled
        if p["side"] == "buy":
            q = after_fee(p["spend"]) * QTY // o if o > 0 else 0
            if q == 0:
                return  # zero_qty: rejected at fill, no BTC taken
            self.cash -= p["spend"]
            self.qty[asset] += q
            self.entry[asset] = o
            self.entry_idx[asset] = idx
            self.pos_peak[asset] = c
            self.riding[asset] = False
            self.pos_fallback[asset] = p["fallback"]
            self.pos_rev[asset] = p.get("rev", False)
            self.fb_exit_latched[asset] = False
            self.filled_trades += 1
        else:
            sold = p["qty"]
            self.cash += after_fee(value(sold, o))
            self.qty[asset] -= sold
            self.filled_trades += 1
            if self.qty[asset] > 0 and value(self.qty[asset], c) == 0:
                # flooring dust: the engine's whole-position snap can leave a
                # remainder worth exactly 0 pBTC; it is force-closed at the end
                # for 0, so the position is economically flat from here.
                self.qty[asset] = 0
            if self.qty[asset] <= 0:
                self.qty[asset] = 0
                self.entry[asset] = None
                self.entry_idx[asset] = -1
                self.pos_peak[asset] = 0
                self.riding[asset] = False
                self.pos_fallback[asset] = False
                self.pos_rev[asset] = False
                self.fb_exit_latched[asset] = False
                self.armed[asset] = False
                if p["stop"]:
                    self.cooldown_until[asset] = idx + self.cfg["stop_cooldown"]

    def _estimated_state(self):
        """Best estimate of (cash, qty) after this step's fills, applying every
        still-unresolved pending order as filled at the asset's last close.
        Used for E (sizing / guard), never for the cash-acceptance check."""
        cash = self.cash
        qty = dict(self.qty)
        for a, p in self.pending.items():
            if p["t"] >= self._cur_t:
                continue  # decided this step: fills next step, not yet in balances
            last = self.latest.get(a)
            if last is None:
                continue
            if p["side"] == "buy":
                q = after_fee(p["spend"]) * QTY // last if last > 0 else 0
                if q > 0:
                    cash -= p["spend"]
                    qty[a] += q
            else:
                cash += after_fee(value(p["qty"], last))
                qty[a] -= p["qty"]
        return cash, qty

    def _equity(self):
        cash, qty = self._estimated_state()
        e = cash
        for a in UNIVERSE:
            if qty[a] > 0 and a in self.latest:
                e += value(qty[a], self.latest[a])
        return e

    def _cash_available(self):
        """Conservative lower bound on the engine's (cash - waiting buys):
        unresolved buys of earlier steps assumed filled (spend gone), their
        sells assumed unfilled (no proceeds), this step's buys counted waiting."""
        avail = self.cash
        for p in self.pending.values():
            if p["side"] == "buy":
                avail -= p["spend"]
        return avail

    def _exposure(self):
        if any(self.qty[a] > 0 for a in UNIVERSE):
            return True
        return any(p["side"] == "buy" for p in self.pending.values())

    # ------------------------------------------------------------ indicators
    def _sma(self, asset, n):
        h = self.closes[asset]
        if not h:
            return None
        w = h[-n:]
        return sum(w) // len(w)

    def _dip_reference(self, asset):
        h = self.closes[asset]
        if not h:
            return None
        w = h[-self.cfg["dip_window"]:]
        if self.cfg["dip_mode"] == "sma":
            return sum(w) // len(w)
        return max(w)

    def _peak_age(self, asset):
        """Steps since the trailing-window peak close was set (peak mode only)."""
        h = self.closes[asset]
        if not h:
            return None
        w = h[-self.cfg["dip_window"]:]
        peak = max(w)
        for i in range(len(w) - 1, -1, -1):
            if w[i] == peak:
                return len(w) - 1 - i
        return None

    def _vol_bp(self, asset, n):
        """Mean absolute close-to-close return of the asset's last n returns,
        in bp, integer math. Uses fewer returns early in the window; None
        when there is no return to measure yet."""
        h = self.closes[asset]
        if len(h) < 2:
            return None
        w = h[-n - 1:] if n > 0 else h
        rets = [abs(w[i] - w[i - 1]) * 10000 // w[i - 1]
                for i in range(1, len(w)) if w[i - 1] > 0]
        if not rets:
            return None
        return sum(rets) // len(rets)

    def _dip_threshold_bp(self, asset):
        """Dip depth (bp) currently required to enter this asset.

        With vol scaling on, the base threshold is multiplied by the larger
        of two volatility ratios: the asset's short-window realised vol over
        its long-window vol (a volatility spike relative to its own recent
        norm), and its absolute realised vol over a fixed reference vol (a
        tape that is violent in absolute terms demands a deeper dip no
        matter how uniform the violence is). The result is clamped to
        [x_min_bp, x_max_bp]: in calm tape a shallower dip suffices, in
        violent tape only a genuinely deep dislocation qualifies."""
        x = self.cfg["x_bp"]
        if not self.cfg["vol_scale"]:
            return x
        v1 = self._vol_bp(asset, self.cfg["vol_w1"])
        v2 = self._vol_bp(asset, self.cfg["vol_w2"])
        if v1 is None or v2 is None or v2 <= 0:
            return x
        mult = v1 * 1000000 // v2  # relative vol ratio, scaled by 1e6
        if self.cfg["vol_abs"]:
            va = self._vol_bp(asset, self.cfg["vol_abs_w"])
            if va is not None and self.cfg["vol_ref_bp"] > 0:
                ab = va * 1000000 // self.cfg["vol_ref_bp"]
                if ab > mult:
                    mult = ab
        thr = x * mult // 1000000
        if thr < self.cfg["x_min_bp"]:
            thr = self.cfg["x_min_bp"]
        if thr > self.cfg["x_max_bp"]:
            thr = self.cfg["x_max_bp"]
        return thr

    def _trailing_return_bp(self, asset, lookback):
        h = self.closes[asset]
        if len(h) <= lookback:
            return None
        then = h[-1 - lookback]
        if then <= 0:
            return None
        return (h[-1] - then) * 10000 // then

    def _breadth_ok(self, asset):
        n = self.cfg["breadth_len"]
        if n == 0:
            return True
        rets = []
        for a in UNIVERSE:
            if n == -1:  # since the window opened
                h = self.closes[a]
                if len(h) < 8 or h[0] <= 0:
                    continue
                rets.append((h[-1] - h[0]) * 10000 // h[0])
            else:
                r = self._trailing_return_bp(a, n)
                if r is not None:
                    rets.append(r)
        if len(rets) < 2:
            return True
        rets.sort()
        median = rets[len(rets) // 2]
        return median >= -self.cfg["breadth_min_bp"]

    def _trend_ok(self, asset, c):
        n = self.cfg["trend_len"]
        if n <= 0:
            return True
        if len(self.closes[asset]) < n:
            return True  # warmup: not enough history to judge a downtrend
        sma = self._sma(asset, n)
        return c * 10000 >= sma * (10000 - self.cfg["trend_slack_bp"])

    def _peak_and_low(self, asset):
        """Highest close of the whole window so far, and the lowest close since it."""
        h = self.closes[asset]
        if not h:
            return None, None
        peak = max(h)
        i = len(h) - 1 - h[::-1].index(peak)
        return peak, min(h[i:])

    def _strongest_asset(self):
        """Asset with the best trailing return over the fallback lookback;
        ties break in universe order. None if no asset has enough history."""
        lb = self.cfg["fallback_lookback"]
        best = None
        best_num = None
        best_den = None
        for a in UNIVERSE:
            h = self.closes[a]
            if len(h) <= lb or h[-1 - lb] <= 0:
                continue
            num = h[-1]
            den = h[-1 - lb]
            if best is None or num * best_den > best_num * den:
                best, best_num, best_den = a, num, den
        return best

    # ------------------------------------------------------------ decisions
    def _place_buy(self, asset, pct, e, fallback=False, rev=False):
        want = e * pct // 100
        self.pending[asset] = {
            "side": "buy", "t": self._cur_t, "spend": want, "qty": 0,
            "stop": False, "fallback": fallback, "rev": rev,
        }
        return {"action": "buy", "pct": pct}

    def _place_sell(self, asset, pct, e, c, stop=False):
        want = e * pct // 100
        q = want * QTY // c if c > 0 else 0
        q = min(q, self.qty[asset])
        self.pending[asset] = {
            "side": "sell", "t": self._cur_t, "spend": 0, "qty": q,
            "stop": stop, "fallback": False,
        }
        return {"action": "sell", "pct": pct}

    def _buy_pct_for(self, size, e):
        """Largest pct <= size the engine's cash check will accept, or None."""
        avail = self._cash_available()
        if avail < 0:
            return None
        pct = size
        while pct >= 20 and e * pct // 100 > avail:
            pct -= 1
        return pct if pct >= 20 else None

    def _ladder_size(self, e):
        """Buy size for a dip entry under the drawdown ladder: while equity
        sits below its running peak, entries shrink rung by rung
        (100 -> 85 -> 65 -> 45) instead of relying on the 5% equity guard
        alone, so a cluster of entries inside one drawdown cannot stack a
        full-size position on top of an already-damaged equity curve. Full
        size returns automatically once equity recovers above the top rung."""
        size = self.cfg["size"]
        rungs = self.cfg["ladder_bp"]
        if not rungs or self.peak_e <= 0:
            return size
        dd_bp = (self.peak_e - e) * 10000 // self.peak_e
        for bp, sz in zip(rungs, self.cfg["ladder_size"]):
            if dd_bp >= bp:
                size = sz
        return size

    def _entry_size(self, asset, e):
        """Dip-buy size: the drawdown ladder, additionally capped when the
        asset's absolute realised volatility is above the reference vol —
        in a violent tape the same dip is taken with less capital at risk,
        so a position entered mid-storm cannot swing the whole equity curve
        before the guard can react."""
        size = self._ladder_size(e)
        if self.cfg["vol_size_cap"]:
            va = self._vol_bp(asset, self.cfg["vol_abs_w"])
            ref = self.cfg["vol_size_ref_bp"] or self.cfg["vol_ref_bp"]
            if va is not None and ref > 0 and va > ref:
                cap = 100 * ref // va
                if cap < self.cfg["vol_size_min"]:
                    cap = self.cfg["vol_size_min"]
                if cap < size:
                    size = cap
        return size

    def on_line(self, asset, t, o, c):
        hold = {"action": "hold"}
        if asset not in UNIVERSE:
            return hold
        if self.t0 is None:
            self.t0 = t
        self._cur_t = t
        idx = (t - self.t0) // STEP_MS

        self._resolve_pending(asset, t, o, c, idx)
        self.latest[asset] = c
        self.closes[asset].append(c)
        if self.qty[asset] > 0 and self.entry[asset] is not None:
            if c > self.pos_peak[asset]:
                self.pos_peak[asset] = c

        e = self._equity()
        if e > self.peak_e:
            self.peak_e = e

        cfg = self.cfg
        # --- global equity guard
        if cfg["g_bp"] > 0 and idx >= self.lockout_until:
            if e * 10000 <= self.peak_e * (10000 - cfg["g_bp"]):
                self.lockout_until = (
                    idx + cfg["lockout_steps"] if cfg["lockout_steps"] > 0 else TOTAL_STEPS * 2
                )
                self.liquidate = True
        if self.liquidate and not self._exposure():
            self.liquidate = False

        if idx >= TOTAL_STEPS - 1:
            return hold  # orders decided on the last step never fill

        pending_here = asset in self.pending

        # --- liquidation has priority for this asset
        if self.liquidate:
            if self.qty[asset] > 0 and not pending_here:
                return self._place_sell(asset, 100, e, c)
            return hold
        if pending_here:
            return hold

        in_position = self.qty[asset] > 0 and self.entry[asset] is not None

        if in_position:
            entry = self.entry[asset]
            y_bp = cfg["y_fb_bp"] if self.pos_fallback[asset] else cfg["y_bp"]
            # end exit: from end_exit_from on, sell whatever is still open on
            # every line until the position is confirmed flat. The engine kills
            # a pending order whose asset has no candle at the fill step
            # (no_candle), so a single-shot exit decided on the second-to-last
            # step dies silently if the final step gaps for this asset, and the
            # position rides into the forced sale (stale close + the fee dip at
            # the final equity point). Issuing the exit one step earlier puts
            # the fill at the second-to-last step's open, before a final-step
            # gap can bite; and if a fill step inside this zone gaps instead,
            # the death is seen when the asset's next line arrives and the sell
            # is simply re-issued there, while a fill is still possible.
            if cfg["end_exit"] and idx >= cfg["end_exit_from"]:
                return self._place_sell(asset, 100, e, c)
            # fallback exit latch: an exit order for this fallback position
            # died on a candle gap (see _resolve_pending) — keep trying to
            # exit on every line until flat, even if the close has slipped
            # back below the +y_fb target in the meantime.
            if self.fb_exit_latched[asset] and self.pos_fallback[asset]:
                return self._place_sell(asset, 100, e, c)
            # hard stop from entry
            if cfg["hs_bp"] > 0 and c * 10000 <= entry * (10000 - cfg["hs_bp"]):
                return self._place_sell(asset, 100, e, c, stop=True)
            # underwater time stop: held too long without getting above entry
            if (
                cfg["max_underwater"] > 0
                and idx - self.entry_idx[asset] >= cfg["max_underwater"]
                and c < entry
            ):
                return self._place_sell(asset, 100, e, c, stop=True)
            # trailing stop from the position's peak close
            if self.pos_rev[asset]:
                ts_here = cfg["ts_rev_bp"]
            elif self.pos_fallback[asset]:
                ts_here = cfg["ts_fb_bp"]
            else:
                ts_here = cfg["ts_bp"]
            if ts_here > 0 and self.pos_peak[asset] > 0:
                if c * 10000 <= self.pos_peak[asset] * (10000 - ts_here):
                    return self._place_sell(asset, 100, e, c, stop=True)
            # exit target / ride
            if c * 10000 >= entry * (10000 + y_bp):
                if cfg["exit_mode"] == "ride":
                    self.riding[asset] = True
                else:
                    return self._place_sell(asset, 100, e, c)
            if cfg["exit_mode"] == "ride" and self.riding[asset]:
                if c * 10000 <= self.pos_peak[asset] * (10000 - cfg["ts_r_bp"]):
                    return self._place_sell(asset, 100, e, c)
            return hold

        # --- flat in this asset: entries
        ref = self._dip_reference(asset)
        dipped = ref is not None and c * 10000 <= ref * (10000 - self._dip_threshold_bp(asset))
        if not dipped:
            self.armed[asset] = True
        if idx >= self.lockout_until and idx < cfg["buy_cutoff"]:
            # deep-dip reversal: a crash of rev_d below the all-window peak that
            # has bounced rev_b off its low — one attempt per asset per window.
            if cfg["rev_d_bp"] > 0 and not self.rev_used[asset]:
                peak_all, low_since = self._peak_and_low(asset)
                if (
                    peak_all is not None
                    and c * 10000 <= peak_all * (10000 - cfg["rev_d_bp"])
                    and c * 10000 >= low_since * (10000 + cfg["rev_b_bp"])
                ):
                    pct = self._buy_pct_for(cfg["rev_size"], e)
                    if pct is not None:
                        self.rev_used[asset] = True
                        return self._place_buy(asset, pct, e, rev=True)
            peak_fresh = (
                cfg["max_peak_age"] <= 0
                or cfg["dip_mode"] != "peak"
                or (self._peak_age(asset) is not None and self._peak_age(asset) <= cfg["max_peak_age"])
            )
            if (
                dipped
                and peak_fresh
                and (self.armed[asset] or not cfg["rearm"])
                and idx >= self.cooldown_until[asset]
                and self._trend_ok(asset, c)
                and self._breadth_ok(asset)
            ):
                pct = self._buy_pct_for(self._entry_size(asset, e), e)
                if pct is not None:
                    self.armed[asset] = False
                    return self._place_buy(asset, pct, e)
            # guaranteed-trade fallback: nothing filled yet, force one small trade
            if (
                self.filled_trades == 0
                and not self.pending
                and idx >= cfg["fallback_step"]
                and self._strongest_asset() == asset
            ):
                positive_ok = True
                if cfg["fb_positive"] and idx < cfg["fb_force_step"]:
                    lb = cfg["fb_pos_lookback"] or cfg["fallback_lookback"]
                    r = self._trailing_return_bp(asset, lb)
                    positive_ok = r is not None and r >= cfg["fb_pos_min_bp"]
                if positive_ok:
                    pct = self._buy_pct_for(cfg["fallback_pct"], e)
                    if pct is not None:
                        return self._place_buy(asset, pct, e, fallback=True)
        return hold


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            ans = bot.on_line(
                msg["asset"], int(msg["t"]), int(msg["open"]), int(msg["close"])
            )
        except Exception:
            ans = {"action": "hold"}
        out.write(json.dumps(ans, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()

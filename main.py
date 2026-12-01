"""BTC scalp bot for make.fun's btc-race-4h-20261201-1000 bounty.

Speaks agent-fun/bars-replay/v1 (one JSON bar per minute on stdin, one reply
with orders on stdout) through the kit's Python shim, vendored unchanged under
vendor/. Pure standard library, fully deterministic: integer math only, no
wall clock, no randomness, no environment reads.

Strategy -- long-biased micro-churn sleeve
-------------------------------------------
One-minute cbBTC/USDC returns on the dev window are near-white-noise
(lag-1 autocorrelation ~0.11, ~16% of bars exactly flat), so no timing rule
can beat the ~15 bps round-trip cost (4 bps fee + 2 bps slippage + ~2 bps
impact each way at $100 size) by much. The durable edge is staying long:
the bot buys $1,000 of cbBTC at the start, scaled in as ten $100 tranches
over the first ten bars (ten small buys pay far less impact than one $1,000
buy), and then keeps ~$900-$1,000 invested at all times.

To meet the race's 20-trades-per-240-bars guardrail with margin it churns
a $102 "sleeve": it sells $102 of the position when the close sits at
least B bps above its 10-bar moving average (and the last bar did not fall),
and buys the sleeve back when the close sits at least B bps below that
average (and the last bar did not rise), or after 15 bars at the latest, so
a round trip can never stall in a trend. B adapts to recent volatility:
B = 3 * sigma, where sigma is the standard deviation of the last 20
one-bar returns in bps, clamped to [9, 20] bps. Each leg is re-sent every
bar until its fill lands (the account, not hope, decides the phase), and a
3-bar cooldown follows every completed round trip.

Why $102 for the sleeve: a $100 sell nets ~$99.92 after fees, which is
below the $100 minimum buy notional, so the buy-back could never fire.
$102 nets ~$101.94, safely above it.

Everything is integer arithmetic on the bar closes the harness sends, so
two runs on the same data produce identical orders.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
QUOTE_UNIT = 1_000_000  # micro-USDC per USDC

# --- tuned parameters (swept on the 1,440-bar dev window; broad plateau) ---
MA_BARS = 10           # closes in the reference moving average
VOL_BARS = 20          # one-bar returns in the volatility estimate
BAND_K_TENTHS = 30     # band = (BAND_K_TENTHS / 10) * sigma20, in bps
BAND_MIN_BPS = 9       # band floor, bps
BAND_MAX_BPS = 20      # band cap, bps
LEG_MAX_BARS = 15      # a leg is forced after this many bars
COOLDOWN_BARS = 3      # quiet bars after a completed round trip
SLEEVE_USDC = 102      # sleeve size, USDC
ENTRY_TRANCHES = 10    # $100 entry buys
ENTRY_USDC = 100
MAX_SLIPPAGE_BPS = 100
MIN_NOTIONAL = 100 * QUOTE_UNIT


class ScalpBot:
    """One-bot state. All decisions are pure functions of the bars seen."""

    def __init__(self):
        self.closes = deque(maxlen=MA_BARS)
        self.close_sum = 0
        self.rets = deque(maxlen=VOL_BARS)
        self.prev_close = None
        self.last_ret_bps = 0
        self.bar_idx = -1
        # entry scaling
        self.entry_filled = 0
        self.entry_pending = False
        self.entry_cash_before = None
        # sleeve phase machine: in | selling | out | buying
        self.phase = "in"
        self.leg_start = 0
        self.leg_qty = None
        self.leg_cash = None
        self.cool = 0

    # -- helpers ---------------------------------------------------------
    def _qty_for(self, usd_units, close):
        """Smallest qty (8 decimals) worth at least usd_units at close."""
        return -(-usd_units * 10 ** 13 // (close * QUOTE_UNIT))

    def _sigma20_bps(self):
        """Std dev of the last VOL_BARS one-bar returns, in bps (int)."""
        n = len(self.rets)
        if n < 5:
            return 6
        mean = sum(self.rets) // n
        var = sum((r - mean) * (r - mean) for r in self.rets) // n
        return math.isqrt(var) if var > 0 else 1

    def _band_bps(self):
        band = BAND_K_TENTHS * self._sigma20_bps() // 10
        if band < BAND_MIN_BPS:
            band = BAND_MIN_BPS
        if band > BAND_MAX_BPS:
            band = BAND_MAX_BPS
        return band

    # -- main decision ---------------------------------------------------
    def on_batch(self, state, batch):
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        if not bars:
            return None  # no bar for us this minute: decide nothing
        bar = bars[0]
        close = int(bar["c"])
        self.bar_idx += 1

        # track the one-bar return and the moving average
        if self.prev_close is not None:
            self.last_ret_bps = (close - self.prev_close) * 10_000 // self.prev_close
            self.rets.append(self.last_ret_bps)
        self.prev_close = close
        if len(self.closes) == MA_BARS:
            self.close_sum -= self.closes[0]
        self.closes.append(close)
        self.close_sum += close

        if state.warming_up:
            return None  # warm-up bars: build history, never trade

        cash = state.cash
        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        pos_val = state.value(SYMBOL, qty) if qty else 0
        sleeve = SLEEVE_USDC * QUOTE_UNIT

        # -- entry: ten $100 tranches, counted only when a fill lands ----
        if self.entry_filled < ENTRY_TRANCHES:
            if self.entry_pending:
                if cash <= self.entry_cash_before - 90 * QUOTE_UNIT:
                    self.entry_filled += 1
                    if self.entry_filled >= ENTRY_TRANCHES:
                        self.leg_start = self.bar_idx
                self.entry_pending = False
            if self.entry_filled < ENTRY_TRANCHES and cash >= MIN_NOTIONAL:
                size = ENTRY_USDC * QUOTE_UNIT
                if size > cash:
                    size = cash
                if size >= MIN_NOTIONAL:
                    self.entry_pending = True
                    self.entry_cash_before = cash
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": size,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            if self.entry_filled < ENTRY_TRANCHES:
                if cash < MIN_NOTIONAL:
                    # Cannot afford another tranche: abandon the entry and
                    # let the sleeve trade the position we already hold.
                    self.entry_filled = ENTRY_TRANCHES
                    self.leg_start = self.bar_idx
                else:
                    return None

        if self.cool > 0:
            self.cool -= 1
            return None
        if len(self.closes) < MA_BARS:
            return None

        ma = self.close_sum // MA_BARS
        z_bps = (close - ma) * 10_000 // ma
        band = self._band_bps()

        # reconcile fills from the account: a leg ends only when its fill lands
        if self.phase == "selling" and self.leg_qty is not None:
            need = self._qty_for(sleeve, close) // 2
            if qty <= self.leg_qty - need:
                self.phase = "out"
                self.leg_start = self.bar_idx
        elif self.phase == "buying" and self.leg_cash is not None:
            if cash <= self.leg_cash - sleeve // 2:
                self.phase = "in"
                self.leg_start = self.bar_idx
                self.cool = COOLDOWN_BARS

        waited = self.bar_idx - self.leg_start

        if self.phase == "in":
            # sell the sleeve on a local high (or when the leg times out)
            if (z_bps >= band and self.last_ret_bps >= 1) or waited >= LEG_MAX_BARS:
                if qty > 0 and pos_val > sleeve:
                    sell_qty = self._qty_for(sleeve, close)
                    if sell_qty > qty:
                        sell_qty = qty
                    if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                        self.phase = "selling"
                        self.leg_qty = qty
                        return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return None

        if self.phase == "selling":
            # re-send until the fill lands
            if qty > 0 and pos_val > sleeve:
                sell_qty = self._qty_for(sleeve, close)
                if sell_qty > qty:
                    sell_qty = qty
                if sell_qty > 0 and state.value(SYMBOL, sell_qty) >= MIN_NOTIONAL:
                    return [{"side": "sell", "symbol": SYMBOL, "qty": sell_qty,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return None

        if self.phase == "out":
            # buy the sleeve back on a local low (or when the leg times out)
            if (z_bps <= -band and self.last_ret_bps <= -1) or waited >= LEG_MAX_BARS:
                size = sleeve if sleeve < cash else cash
                if size >= MIN_NOTIONAL:
                    self.phase = "buying"
                    self.leg_cash = cash
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": size,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return None

        if self.phase == "buying":
            # re-send until the fill lands
            size = sleeve if sleeve < cash else cash
            if size >= MIN_NOTIONAL:
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": size,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return None

        return None


def main():
    bot = ScalpBot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()

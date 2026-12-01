"""cbBTC one-minute scalp bot for the make.fun BTC race.

Idea in one paragraph: the market's one-minute wiggles are mostly noise,
so the bot stays long almost all of the time and only churns a small
slice of the position around a slow anchor. It loads the full $1,000 in
ten equal slices, then keeps working a $102 slice: selling the slice
when the price stretches far above its recent anchor and buying it back
when it dips far below, with the stretch sized by how jumpy the market
has been lately. Every leg is re-issued until its fill is actually
reported, so the bot's picture of what it holds always comes from the
exchange's own fill reports, never from hope.

All numbers are integers. No clock, no randomness, no environment reads,
so two runs over the same bars answer byte for byte the same.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

TICKER = "CBBTC"
UNITS_PER_DOLLAR = 1_000_000

# How the bot behaves. Tuned on the published dev window; the plateau
# around these values is flat, so small moves change little.
ANCHOR_BARS = 10        # bars averaged into the anchor price
VOL_BARS = 20           # one-bar returns averaged into the volatility read
VOL_MULT = 3            # band width = this multiple of the volatility read
BAND_FLOOR_BPS = 9      # narrowest the band ever gets
BAND_CEIL_BPS = 20      # widest the band ever gets
LEG_LIMIT_BARS = 15     # a leg is forced once it has lived this long
REST_BARS = 3           # quiet bars after a round trip completes
SLICE_DOLLARS = 104     # size of the churned slice, by value at the close
LOAD_DOLLARS = 100      # size of one loading slice
LOAD_SLICES = 10        # loading slices until fully invested
SLIP_LIMIT_BPS = 250    # max move from the last close a fill may take
DRIFT_TOL_BPS = 1       # a bar counts as "not falling/rising" within this


class ChurnBot:
    """Keeps the bot's picture of the market and of its own position."""

    def __init__(self, hello):
        scales = hello["symbols"][0]
        self.qty_scale = scales["qty_scale"]
        self.price_scale = scales["price_scale"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.closes = []          # closes seen, oldest first
        self.moves = []           # one-bar returns in bps, oldest first
        self.last_close = None
        self.loaded_slices = 0    # loading slices whose fills landed
        self.slice_no = 0         # loading slice currently being placed
        self.open_load_id = None  # client id of a loading order awaiting its fill
        self.held_qty = 0         # total CBBTC held, from fill reports
        self.slice_qty = 0        # CBBTC of the churned slice currently held
        self.slice_carved = False
        self.leg_age = 0          # bars since the slice last changed hands
        self.rest = 0             # quiet bars still to sit out
        self.leg_no = 0           # counts slice legs, for unique client ids

    def qty_for(self, dollars, price):
        """CBBTC quantity worth `dollars` at `price` (both integer units)."""
        notional = dollars * UNITS_PER_DOLLAR
        return (
            notional
            * 10 ** (self.qty_scale + self.price_scale)
            // (price * 10 ** self.quote_scale)
        )

    def absorb_fills(self, batch):
        """Fold the previous bar's fill reports into the bot's picture."""
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            if fill.get("status") != "filled":
                if cid == self.open_load_id:
                    self.open_load_id = None
                continue
            qty = int(fill.get("qty", "0"))
            if cid.startswith("in"):
                self.loaded_slices += 1
                self.slice_no += 1
                self.held_qty += qty
                if cid == self.open_load_id:
                    self.open_load_id = None
            elif cid.startswith("sx"):
                # The slice is out, whatever quantity the fill took.
                self.slice_qty = 0
                self.leg_age = 0
            elif cid.startswith("bx"):
                self.slice_qty = qty
                self.leg_age = 0
                self.rest = REST_BARS

    def note_bar(self, close):
        """Record a fresh close and the one-bar move that produced it."""
        if self.last_close is not None:
            self.moves.append((close - self.last_close) * 10_000 // self.last_close)
            self.moves = self.moves[-40:]
        self.closes.append(close)
        self.closes = self.closes[-40:]
        self.last_close = close
        if self.slice_carved:
            self.leg_age += 1
            if self.rest > 0:
                self.rest -= 1

    def anchor_and_band(self):
        """(anchor price, band bps): None anchor until enough bars exist."""
        if len(self.closes) < ANCHOR_BARS:
            return None, BAND_CEIL_BPS
        anchor = sum(self.closes[-ANCHOR_BARS:]) // ANCHOR_BARS
        if len(self.moves) < VOL_BARS:
            return anchor, BAND_CEIL_BPS
        recent = self.moves[-VOL_BARS:]
        mean = sum(recent) // VOL_BARS
        spread = sum((m - mean) * (m - mean) for m in recent) // VOL_BARS
        band = VOL_MULT * math.isqrt(spread)
        if band < BAND_FLOOR_BPS:
            band = BAND_FLOOR_BPS
        if band > BAND_CEIL_BPS:
            band = BAND_CEIL_BPS
        return anchor, band

    def loading_order(self, state):
        """Next loading slice, or nothing while one is still in flight."""
        if self.open_load_id is not None:
            return []
        if state.cash < LOAD_DOLLARS * UNITS_PER_DOLLAR:
            return []
        cid = "in%d" % self.slice_no
        self.open_load_id = cid
        return [
            {
                "side": "buy",
                "symbol": TICKER,
                "notional_quote_units": LOAD_DOLLARS * UNITS_PER_DOLLAR,
                "max_slippage_bps": SLIP_LIMIT_BPS,
                "client_id": cid,
            }
        ]

    def slice_orders(self, state, close):
        """Churn the slice around the anchor, or sit out the rest."""
        if self.rest > 0:
            return []
        anchor, band = self.anchor_and_band()
        if anchor is None:
            return []
        stretch = (close - anchor) * 10_000 // anchor
        drift = self.moves[-1] if self.moves else 0
        if self.slice_qty > 0:
            stretched_up = stretch >= band and drift >= -DRIFT_TOL_BPS
            if stretched_up or self.leg_age >= LEG_LIMIT_BARS:
                # Sell a slice worth SLICE_DOLLARS at this close. Sizing by
                # value, not by the quantity carved at entry, keeps the sale
                # above the $100 minimum even after the price has slipped:
                # a fixed quantity can fall under it and then be refused
                # on every bar, stalling the bot for the rest of the run.
                sell_qty = self.qty_for(SLICE_DOLLARS, close)
                if sell_qty > self.held_qty:
                    sell_qty = self.held_qty
                if sell_qty <= 0:
                    return []
                cid = "sx%d" % self.leg_no
                self.leg_no += 1
                return [
                    {
                        "side": "sell",
                        "symbol": TICKER,
                        "qty": sell_qty,
                        "max_slippage_bps": SLIP_LIMIT_BPS,
                        "client_id": cid,
                    }
                ]
            return []
        stretched_down = stretch <= -band and drift <= DRIFT_TOL_BPS
        if stretched_down or self.leg_age >= LEG_LIMIT_BARS:
            spend = SLICE_DOLLARS * UNITS_PER_DOLLAR
            if spend > state.cash:
                spend = state.cash
            if spend < LOAD_DOLLARS * UNITS_PER_DOLLAR:
                return []
            cid = "bx%d" % self.leg_no
            self.leg_no += 1
            return [
                {
                    "side": "buy",
                    "symbol": TICKER,
                    "notional_quote_units": spend,
                    "max_slippage_bps": SLIP_LIMIT_BPS,
                    "client_id": cid,
                }
            ]
        return []

    def decide(self, state, batch):
        """One reply's orders for the bar this batch just closed."""
        self.absorb_fills(batch)
        close = state.close(TICKER)
        if close is None:
            return []
        self.note_bar(close)
        if state.warming_up:
            return []
        if self.loaded_slices < LOAD_SLICES:
            return self.loading_order(state)
        if not self.slice_carved:
            self.slice_qty = self.qty_for(SLICE_DOLLARS, close)
            if self.slice_qty > self.held_qty:
                self.slice_qty = self.held_qty
            self.slice_carved = True
            self.leg_age = 0
        return self.slice_orders(state, close)


BOT = None


def on_hello(state):
    global BOT
    BOT = ChurnBot(state.hello)


def on_batch(state, batch):
    return BOT.decide(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch, on_hello=on_hello)

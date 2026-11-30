"""BTC Momentum Bot: a slow EMA-crossover trend follower for cbBTC on 1-minute bars.

Strategy (original design, written for this competition):
  - Track EMA(30) and EMA(120) of the bar closes. The slow pair only moves on
    sustained multi-hour drifts, so it stays out of the 1-minute chop that
    eats a fast crossover alive in fees.
  - Enter long when the fast EMA sits at least 5 bps above the slow EMA:
    the crossover is confirmed by a real gap, not a one-bar wiggle.
  - Size each entry at 70% of cash. A full-size round trip pays roughly
    40 bps in fee, slippage and pool impact at this pool's depth, so a
    smaller stake keeps the impact down while still catching the move.
  - Exit on the first of: the fast EMA crossing back under the slow EMA,
    or the close falling to a trailing stop that ratchets up from the
    highest close since entry (1.2% behind the peak, floored at entry
    +0.2% once the trade is 1% in profit, so a winner can never turn
    into more than a scratch loss).
  - Long only, at most one open position, standard library only.
  - Deterministic: EMAs in float64, no clock, no randomness, no files,
    no environment reads. The same bars always give the same orders.

Wire protocol: agent-fun/bars-replay/v1, spoken through the vendored
makefun_bars shim (byte-identical copy of the kit SDK under vendor/).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

FAST_SPAN = 30
SLOW_SPAN = 150
# Enter only when the fast EMA clears the slow one by this many bps of price.
GAP_MIN_BPS = 5
# Trailing stop: this many bps behind the highest close since entry.
TRAIL_BPS = 120
# Once the trade is this far in profit (bps above entry), the stop is
# floored at entry plus BE_FLOOR_BPS, so a winner cannot go red.
BE_TRIGGER_BPS = 100
BE_FLOOR_BPS = 20
# Buy this share of cash on each entry (8/10).
SIZE_NUM = 8
SIZE_DEN = 10
# Slippage cap on every order, bps past the close it was decided on.
MAX_SLIPPAGE_BPS = 150


class Ema:
    """One exponential moving average over bar closes.

    Seeded as the plain mean of its first `span` closes, then updated
    with the standard 2 / (span + 1) factor. Deterministic float64.
    """

    __slots__ = ("span", "warm", "value")

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def push(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / self.span

    @property
    def ready(self):
        return self.value is not None


class Bot:
    """Per-run state: the two EMAs and the open trade's stop ladder."""

    def __init__(self):
        self.fast = Ema(FAST_SPAN)
        self.slow = Ema(SLOW_SPAN)
        # Highest close (raw price units) since the current entry.
        self.peak = None
        # Fill price of the current entry (raw price units).
        self.entry = None
        # Trailing stop level (raw price units) for the current entry.
        self.stop = None

    def on_fill(self, fill):
        """Fold a fill of this run's orders into the stop ladder."""
        if fill.get("symbol") != SYMBOL or fill.get("status") != "filled":
            return
        price = int(fill["price"])
        if fill["side"] == "buy":
            self.entry = price
            self.peak = price
            self.stop = price * (10000 - TRAIL_BPS) / 10000.0
        elif fill["side"] == "sell":
            self.entry = None
            self.peak = None
            self.stop = None

    def on_batch(self, state, batch):
        # Fills first: they happened at this bar's open, before its close.
        for fill in batch.get("fills", []):
            self.on_fill(fill)

        close = None
        for bar in batch.get("bars", []):
            if bar.get("symbol") != SYMBOL:
                continue
            close = float(bar["c"])
            self.fast.push(close)
            self.slow.push(close)

        if state.warming_up or close is None:
            return []

        held = state.positions.get(SYMBOL)
        if held is not None and self.entry is not None:
            # Ratchet the stop up from the peak, floored at breakeven
            # once the trade is far enough in profit.
            if close > self.peak:
                self.peak = close
                self.stop = max(self.stop, self.peak * (10000 - TRAIL_BPS) / 10000.0)
                if self.peak >= self.entry * (10000 + BE_TRIGGER_BPS) / 10000.0:
                    self.stop = max(self.stop, self.entry * (10000 + BE_FLOOR_BPS) / 10000.0)
            bearish = self.slow.ready and self.fast.value < self.slow.value
            if close <= self.stop or bearish:
                return [{
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": held.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }]
            return []

        if held is None and self.fast.ready and self.slow.ready:
            gap_bps = (self.fast.value - self.slow.value) / close * 10000.0
            if gap_bps >= GAP_MIN_BPS:
                notional = state.cash * SIZE_NUM // SIZE_DEN
                min_notional = int(state.hello["fees"]["min_notional_quote_units"])
                if notional >= min_notional:
                    return [{
                        "side": "buy",
                        "symbol": SYMBOL,
                        "notional_quote_units": notional,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }]
        return []


BOT = Bot()
makefun_bars.run(BOT.on_batch)

"""cbBTC 24h race bot for agent-fun/bars-replay/v1.

The harness sends hello once, then one batch per minute; each batch carries
the bar that just closed. This bot keeps the bar history, computes a small
set of trend and volatility indicators from closes, and answers every batch
with orders (or none). Orders decided on one bar fill at the next bar's
open, so every decision here is made on closes only and sized to survive
the 4 bps fee, 2 bps slippage and pool impact of a round trip.

Strategy, in one paragraph: long only, one position at a time, near-full
size. Enter on a dip inside an uptrend, or on a breakout to a new 120-bar
high with momentum. Leave on a volatility-scaled trailing stop (150 bps
floor, wide enough to ride a grind-up in one round trip instead of being
whipsawed out of it), a hard stop, or a trend break. A 12% equity
drawdown guard flattens and halts.
If no trade has filled by late in the window, a small insurance buy keeps
the entry inside the race guardrails. Everything is deterministic: no
clock, no environment, no files, no randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10000.0
MAX_SLIPPAGE_BPS = 200
MIN_NOTIONAL = 1_000_000  # 1 USDC in quote units
SIZE_FRACTION = 0.995
COOLDOWN_BARS = 30
COOLDOWN_AFTER_LOSS_BARS = 90
MAX_ROUND_TRIPS = 12
HARD_STOP_BPS = 70.0
TREND_BREAK_BPS = 30.0
DD_GUARD = 0.12
INSURANCE_SEQ = 1300
INSURANCE_LAST_SEQ = 1430
INSURANCE_FRACTION = 0.05
NO_ENTRY_AFTER = 1400
DIP_RET30_BPS = -40.0
DIP_BELOW_SMA_BPS = 40.0
DIP_WORTH_RET30_BPS = -70.0
DIP_WORTH_BELOW_BPS = 50.0
BREAKOUT_RET30_BPS = 30.0
TRAIL_MIN_BPS = 150.0
TRAIL_K = 3.0
TRAIL_TIGHTEN_AT_BPS = 150.0
TRAIL_TIGHTEN_FACTOR = 0.6
TRAIL_TIGHTEN_FLOOR_BPS = 60.0
BREAKOUT_MAX_EXT_BPS = 200.0
BREAKOUT_MIN_RET120_BPS = 0.0
BREAKOUT_REQUIRE_EMA = False
IMPACT_SOFT_CAP_BPS = 30
FAST_MIN_BARS = 61
FAST_DIP_RET30_BPS = -50.0
FAST_DIP_BELOW_BPS = 30.0
FAST_WORTH_RET30_BPS = -70.0
FAST_WORTH_BELOW_BPS = 60.0


class Bot:
    """Stateful strategy: one instance answers every batch of the run."""

    def __init__(self):
        self.symbol = None
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.peak_equity = None
        self.halted = False
        self.entries = 0
        self.round_trips = 0
        self.was_held = False
        self.cooldown_until = -1
        self.peak_value = 0
        self.entry_seq = -1
        self.entry_equity = 0

    def on_hello(self, state):
        # hello names the universe; this race trades a single symbol.
        self.symbol = next(iter(state.symbols))
        self.peak_equity = state.equity

    # -- indicators over the bar closes seen so far ---------------------

    def _ret_bps(self, lookback):
        """Trailing return over `lookback` bars, in bps (None if short)."""
        if len(self.closes) <= lookback:
            return None
        past = self.closes[-1 - lookback]
        if past <= 0:
            return None
        return (self.closes[-1] / past - 1.0) * BPS

    def _sma(self, window):
        if len(self.closes) < window:
            return None
        return sum(self.closes[-window:]) / window

    def _sigma_bps(self, window=60):
        """Stdev of the last `window` one-bar returns, in bps."""
        if len(self.closes) < window + 1:
            return None
        rets = []
        tail = self.closes[-(window + 1):]
        for i in range(1, len(tail)):
            if tail[i - 1] > 0:
                rets.append((tail[i] / tail[i - 1] - 1.0) * BPS)
        if len(rets) < 10:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def _prior_high(self, window=120):
        """Highest close of the `window` bars before the current bar."""
        if len(self.closes) < window + 1:
            return None
        return max(self.closes[-(window + 1):-1])

    # -- order helpers ----------------------------------------------------

    def _buy_order(self, state, notional):
        room = state.weight_room(self.symbol)
        spend = min(notional, state.cash, room)
        # Thin pool: halve once rather than pay outsized impact.
        impact = state.impact_bps(self.symbol, spend)
        if impact is not None and impact > IMPACT_SOFT_CAP_BPS:
            spend //= 2
        if spend < MIN_NOTIONAL:
            return None
        return {
            "side": "buy",
            "symbol": self.symbol,
            "notional_quote_units": spend,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell_all_order(self, state):
        held = state.positions.get(self.symbol)
        if held is None or held.qty <= 0:
            return None
        return {
            "side": "sell",
            "symbol": self.symbol,
            "qty": held.qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- the per-batch decision ------------------------------------------

    def on_batch(self, state, batch):
        seq = batch["seq"]
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == self.symbol:
                bar = b
                break
        if bar is None:
            # No bar for our symbol in this batch: never trade on stale data.
            return []
        close = int(bar["c"])
        self.closes.append(close)
        if self.ema_fast is None:
            self.ema_fast = float(close)
            self.ema_slow = float(close)
        else:
            self.ema_fast += (2.0 / 31.0) * (close - self.ema_fast)
            self.ema_slow += (2.0 / 121.0) * (close - self.ema_slow)

        held = state.positions.get(self.symbol)
        is_held = held is not None and held.qty > 0
        if is_held and not self.was_held:
            self.entries += 1
            self.entry_seq = seq
            self.entry_equity = state.equity
            self.peak_value = state.value(self.symbol, held.qty)
        if self.was_held and not is_held:
            self.round_trips += 1
            lost = state.equity < self.entry_equity
            wait = COOLDOWN_AFTER_LOSS_BARS if lost else COOLDOWN_BARS
            self.cooldown_until = seq + wait
            self.peak_value = 0
        self.was_held = is_held

        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity

        if state.warming_up:
            return []

        # Equity drawdown guard: flatten and halt for the rest of the race.
        if self.peak_equity and state.equity < self.peak_equity * (1.0 - DD_GUARD):
            self.halted = True
        if self.halted:
            order = self._sell_all_order(state)
            return [order] if order else []

        if is_held:
            return self._exit_orders(state, held, close)
        return self._entry_orders(state, seq, close)

    def _exit_orders(self, state, held, close):
        value = state.value(self.symbol, held.qty)
        if value > self.peak_value:
            self.peak_value = value
        cost = held.cost if held.cost > 0 else value
        unreal_bps = (value / cost - 1.0) * BPS if cost > 0 else 0.0

        sigma = self._sigma_bps(60) or 10.0
        trail_bps = max(TRAIL_MIN_BPS, TRAIL_K * sigma * math.sqrt(30.0))
        if unreal_bps >= TRAIL_TIGHTEN_AT_BPS:
            trail_bps = max(TRAIL_TIGHTEN_FLOOR_BPS, trail_bps * TRAIL_TIGHTEN_FACTOR)

        trailing_hit = (
            self.peak_value > 0
            and value <= self.peak_value * (1.0 - trail_bps / BPS)
        )
        hard_hit = unreal_bps <= -HARD_STOP_BPS
        trend_hit = close < self.ema_slow * (1.0 - TREND_BREAK_BPS / BPS)
        if trailing_hit or hard_hit or trend_hit:
            order = self._sell_all_order(state)
            return [order] if order else []
        return []

    def _entry_orders(self, state, seq, close):
        # Guardrail insurance: at least one filled trade must exist.
        if self.entries == 0 and INSURANCE_SEQ <= seq <= INSURANCE_LAST_SEQ:
            ret30 = self._ret_bps(30)
            calm = ret30 is None or ret30 >= -10.0
            if calm or seq >= 1400:
                notional = int(state.equity * INSURANCE_FRACTION)
                order = self._buy_order(state, notional)
                return [order] if order else []
            return []

        if seq > NO_ENTRY_AFTER or seq < self.cooldown_until:
            return []
        if self.round_trips >= MAX_ROUND_TRIPS:
            return []

        sma120 = self._sma(120)
        ret30 = self._ret_bps(30)
        ret120 = self._ret_bps(120)
        if sma120 is None or ret120 is None:
            return self._fast_entry_orders(state, close, ret30)
        if ret30 is None:
            return []

        uptrend = close > sma120 or (self.ema_fast > self.ema_slow and ret120 > 0.0)
        if not uptrend:
            return []

        below_sma_bps = (sma120 / close - 1.0) * BPS
        dip = ret30 <= DIP_RET30_BPS or below_sma_bps >= DIP_BELOW_SMA_BPS
        # The expected bounce must clear roughly twice the round-trip cost.
        dip_worth_it = dip and (
            below_sma_bps >= DIP_WORTH_BELOW_BPS or ret30 <= DIP_WORTH_RET30_BPS
        )

        prior_high = self._prior_high(120)
        extended = (close / sma120 - 1.0) * BPS > BREAKOUT_MAX_EXT_BPS
        breakout = (
            prior_high is not None
            and close > prior_high
            and ret30 >= BREAKOUT_RET30_BPS
            and ret120 >= BREAKOUT_MIN_RET120_BPS
            and (self.ema_fast > self.ema_slow or not BREAKOUT_REQUIRE_EMA)
            and not extended
        )

        if dip_worth_it or breakout:
            notional = int(state.cash * SIZE_FRACTION)
            order = self._buy_order(state, notional)
            return [order] if order else []
        return []

    def _fast_entry_orders(self, state, close, ret30):
        """Early-window fallback: 60-bar indicators until the 120-bar ones exist.

        The race window's first two hours would otherwise be blind. The bar
        is set a little higher than the main path: a 60-bar regime is noisier.
        """
        if len(self.closes) < FAST_MIN_BARS or ret30 is None:
            return []
        sma60 = self._sma(60)
        ret60 = self._ret_bps(60)
        if sma60 is None or ret60 is None:
            return []
        if not (self.ema_fast > sma60 and ret60 > 0.0):
            return []
        below_bps = (sma60 / close - 1.0) * BPS
        dip = ret30 <= FAST_DIP_RET30_BPS or below_bps >= FAST_DIP_BELOW_BPS
        worth_it = dip and (
            ret30 <= FAST_WORTH_RET30_BPS or below_bps >= FAST_WORTH_BELOW_BPS
        )
        if worth_it:
            notional = int(state.cash * SIZE_FRACTION)
            order = self._buy_order(state, notional)
            return [order] if order else []
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()

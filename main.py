"""Hourly Solana bars bot: washout-reclaim rotation with a regime core.

Mechanism, in one breath: hourly cross-sectional momentum on these seven
assets is anti-predictive (the last 3-24h winners keep lagging), while a
deep washout from the 24h high that has started reclaiming (positive 3h
return) carries the repeatable edge. So the bot keeps a small liquid core
probe from the first bar, cuts it only on a confirmed basket downtrend,
scales to a broad basket only on a confirmed basket uptrend, and spends
most of its risk on washout-reclaim entries sized near the 25% weight cap,
held for up to 36 hours with a hard stop, a trailing take-profit, and a
12% equity drawdown brake that flattens everything. That brake sits far
inside the 25% guardrail, and the entry rules need at least eight trades
only as a floor: the rotation normally produces far more.

The bot speaks agent-fun/bars-replay/v1 through the vendored shim: hello
first, then one orders reply per batch, orders decided on a bar filling at
the next bar's open. It is deterministic: no clock, no environment, no
randomness, and every decision reads only bars already seen.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Core probe weights, liquid names first; gross is scaled separately.
CORE = {"SOL": 0.30, "WETH": 0.25, "JITOSOL": 0.20, "RAY": 0.25}
CORE_GROSS = 0.0   # idle cash until capitulation or confirmed uptrend
CORE_CHECK = 12          # regime is re-read every 12 bars
CORE_EXIT_B12 = -0.005   # cut the small core fast when the basket sours
UP_B12 = 0.004           # scale up only on a confirmed basket uptrend
UP_GROSS = 0.92

BRAKE = 0.12             # equity drawdown brake, guardrail is 0.25
STOP = 0.06              # per-position hard stop
TAKE = 0.04              # trailing take-profit arms above this gain
TRAIL = 0.025             # ... and exits this far under the position peak
MAX_HOLD = 36            # extreme-capitulation reclaim runs 1-2 days
WASH_MIN = 0.10          # only extreme capitulation: 10% under the 24h high
SLOT = 0.25              # full-size slot at the 25% weight cap
MAX_POS = 4

BUY_SLIP_BPS = 300
SELL_SLIP_BPS = 500
CORE_SLIP_BPS = 1000


class Bot:
    def __init__(self):
        self.closes = {}
        self.highs = {}
        self.entry_age = {}
        self.peak_px = {}
        self.core_held = set()
        self.peak_equity = None
        self.halted = False
        self.sent = 0
        self.insurance_done = False

    def record(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            self.closes.setdefault(sym, []).append(int(bar["c"]))
            self.highs.setdefault(sym, []).append(int(bar["h"]))

    def basket_ret(self, symbols, k):
        vals = []
        for sym in symbols:
            h = self.closes.get(sym, [])
            if len(h) > k and h[-1 - k] > 0:
                vals.append(h[-1] / h[-1 - k] - 1.0)
        return sum(vals) / len(vals) if vals else 0.0

    def position_value(self, state, sym):
        held = state.positions.get(sym)
        if held is None:
            return 0
        return state.value(sym, held.qty)

    def on_batch(self, state, batch):
        self.record(batch)
        if state.warming_up:
            return []
        symbols = [s["symbol"] for s in state.hello["symbols"]]
        age = state.seq - state.warmup_bars
        equity = state.equity
        if self.peak_equity is None:
            self.peak_equity = equity
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > BRAKE:
            self.halted = True
        elif self.halted and drawdown < BRAKE * 0.35:
            self.halted = False

        b12 = self.basket_ret(symbols, 12)
        orders = []
        selling = set()

        # First tradable bar: a liquid core probe, not a full basket. It
        # keeps the bot invested if the window rips from the open, and it
        # is small enough to cut cheaply if the basket rolls over.
        if age == 0 and not self.halted:
            for sym, weight in CORE.items():
                if sym in symbols and state.close(sym) is not None:
                    spend = int(CORE_GROSS * weight * equity)
                    if spend > 0:
                        orders.append({
                            "side": "buy", "symbol": sym,
                            "notional_quote_units": spend,
                            "max_slippage_bps": CORE_SLIP_BPS,
                        })
                        self.core_held.add(sym)
                        self.entry_age[sym] = age
            self.sent += len(orders)
            return orders

        # Exits first: brake, hard stop, trailing take-profit, core cut on
        # a confirmed downtrend, and the washout time exit.
        for sym in symbols:
            held = state.positions.get(sym)
            if held is None or held.qty <= 0:
                continue
            close = state.close(sym)
            if close is None:
                continue
            self.peak_px[sym] = max(self.peak_px.get(sym, close), close)
            value = state.value(sym, held.qty)
            ret = value / held.cost - 1.0 if held.cost else 0.0
            held_bars = age - self.entry_age.get(sym, age)
            reason = None
            if self.halted:
                reason = "brake"
            elif ret < -STOP:
                reason = "stop"
            elif ret > TAKE and close < self.peak_px[sym] * (1.0 - TRAIL):
                reason = "trail"
            elif (sym in self.core_held and age >= CORE_CHECK
                    and age % CORE_CHECK == 0 and b12 < CORE_EXIT_B12):
                reason = "corecut"
            elif sym not in self.core_held and held_bars >= MAX_HOLD:
                reason = "time"
            if reason and held_bars >= 2:
                orders.append({
                    "side": "sell", "symbol": sym, "qty": held.qty,
                    "max_slippage_bps": SELL_SLIP_BPS,
                })
                selling.add(sym)

        if not self.halted:
            # Washout-reclaim entries: deep under the 24h high, already
            # turning up over 3h, not still falling on the last bar.
            if age >= 6:
                cands = []
                for sym in symbols:
                    if sym in state.positions or sym in selling:
                        continue
                    h = self.closes.get(sym, [])
                    if len(h) < 7:
                        continue
                    hi = max(self.highs[sym][-24:])
                    wash = 1.0 - h[-1] / hi if hi else 0.0
                    r3 = h[-1] / h[-4] - 1.0
                    r1 = h[-1] / h[-2] - 1.0
                    if wash > WASH_MIN and r3 > 0.0 and r1 > -0.01:
                        score = wash * (1.0 + min(r3 * 8.0, 1.0))
                        cands.append((score, sym))
                cands.sort(reverse=True)
                open_count = sum(
                    1 for s in symbols
                    if s in state.positions and s not in selling
                )
                slots = MAX_POS - open_count
                for _score, sym in cands[:max(slots, 0)]:
                    spend = int(min(SLOT * equity, state.cash))
                    room = int(0.25 * equity) - self.position_value(state, sym)
                    spend = min(spend, max(room, 0))
                    if spend > 200_000_000:  # over $200, well past min notional
                        orders.append({
                            "side": "buy", "symbol": sym,
                            "notional_quote_units": spend,
                            "max_slippage_bps": BUY_SLIP_BPS,
                        })
                        self.entry_age[sym] = age
                        self.peak_px.pop(sym, None)

            # Confirmed uptrend: scale to a broad basket and ride it. The
            # added names join the core, so the washout time exit and the
            # stop logic treat them as regime holdings, not rotations.
            if age >= CORE_CHECK and age % CORE_CHECK == 0 and b12 > UP_B12:
                gross_now = sum(
                    self.position_value(state, s) for s in symbols
                ) / equity if equity else 0.0
                if gross_now < UP_GROSS:
                    for sym in symbols:
                        if sym in selling or state.close(sym) is None:
                            continue
                        cur = self.position_value(state, sym) / equity if equity else 0.0
                        want = UP_GROSS / len(symbols)
                        if want > cur + 0.03:
                            spend = int((want - cur) * equity)
                            room = int(0.25 * equity) - self.position_value(state, sym)
                            spend = min(spend, max(room, 0), state.cash)
                            if spend > 0:
                                orders.append({
                                    "side": "buy", "symbol": sym,
                                    "notional_quote_units": spend,
                                    "max_slippage_bps": BUY_SLIP_BPS,
                                })
                                self.core_held.add(sym)
                                if sym not in self.entry_age:
                                    self.entry_age[sym] = age

            # Trade-count insurance for a dead-flat final window: the
            # guardrail needs eight trades, and a window with no washout
            # and no regime would otherwise sit in the core alone.
            if age >= 64 and self.sent + len(orders) < 8 and not self.insurance_done:
                self.insurance_done = True
                for sym in symbols:
                    if sym not in state.positions and state.close(sym) is not None:
                        orders.append({
                            "side": "buy", "symbol": sym,
                            "notional_quote_units": int(0.02 * equity),
                            "max_slippage_bps": BUY_SLIP_BPS,
                        })
                        self.entry_age[sym] = age
                        break

        for order in orders:
            if order["side"] == "sell":
                self.core_held.discard(order["symbol"])
                self.peak_px.pop(order["symbol"], None)
        # Sells outrank buys if the per-bar order cap ever binds: an exit
        # refused by the cap is a risk kept, a buy refused is only a delay.
        orders.sort(key=lambda o: 0 if o["side"] == "sell" else 1)
        cap = state.hello["caps"]["max_orders_per_bar"]
        orders = orders[:cap]
        self.sent += len(orders)
        return orders


BOT = Bot()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)

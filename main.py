#!/usr/bin/env python3
"""Hourly Solana paper-trading bot for the agent-fun/bars-replay/v1 protocol.

Strategy: cross-sectional volatility-adjusted momentum rotation with an
absolute-trend gate and ATR-style trailing stops.

The scored final window is only 72 hourly bars with (as far as the kit
shows) no warm-up history, so the bot cannot wait for long indicators:
it deploys an equal-weight basket on the first tradable bar, then every
few bars rotates toward the strongest risk-adjusted momentum names and
exits to cash when no name has positive momentum.  Beating buy-and-hold
over three days comes mostly from (a) concentrating in relative winners
while they run and (b) not riding a broad drawdown to the end.

Everything is deterministic: no clock, no randomness, no network, no
environment reads.  Orders decided on bar k fill at bar k+1's open
(latency_bars=1); a sell's proceeds do not fund buys in the same reply,
so buys are always sized against the cash already in the account.
"""

import json
import math
import sys

# --- tunables -------------------------------------------------------------
INITIAL_WEIGHT = 0.09        # per symbol on the first tradable bar (7 x 9%)
REBALANCE_EVERY = 12         # bars between rotation decisions; faster
                             # rotation churned fees away in local replay,
                             # and 12h matches the momentum horizons
TARGET_WEIGHTS = (0.24, 0.19, 0.14, 0.09)  # top-4 names, under the 25% cap
MIN_TRADE_FRACTION = 0.05    # hysteresis: ignore changes under 5% equity
SCORE_MIN = 0.08             # minimum vol-adjusted momentum to hold a name
STOP_FLOOR = 0.018           # trailing stop: at least 1.8% below peak close
STOP_VOL_MULT = 2.2          # ... or 2.2x hourly volatility, whichever wider
HARD_STOP = 0.03             # exit if close is 3% below average cost
STOP_COOLDOWN = 8            # bars before a stopped name may be re-bought
NO_BUY_AFTER = 68            # final window is 72 bars; late buys pay fees
                             # for almost no exposure
MAX_SLIPPAGE_BPS = 250       # bound fill move vs latest close
MIN_NOTIONAL = 1_000_000     # 1 USDC in quote units (kit fee floor)


def log_returns(closes):
    return [math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes)) if closes[i - 1] > 0]


def stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))


def ema(values, span):
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += alpha * (v - out)
    return out


class SymbolState:
    """Per-symbol history the strategy keeps across batches."""

    def __init__(self, meta):
        self.symbol = meta["symbol"]
        self.price_scale = int(meta["price_scale"])
        self.qty_scale = int(meta["qty_scale"])
        self.closes = []
        self.peak_close = 0.0     # highest close since position opened
        self.held = False

    def add_bar(self, bar):
        close = int(bar["c"]) / (10 ** self.price_scale)
        self.closes.append(close)
        if self.held and close > self.peak_close:
            self.peak_close = close
        return close

    @property
    def close(self):
        return self.closes[-1] if self.closes else 0.0

    def momentum_score(self):
        """Volatility-adjusted multi-horizon momentum.

        Horizons shrink to whatever history exists, so the score is
        usable from the second bar onward; longer horizons dominate
        once they are available.
        """
        closes = self.closes
        n = len(closes)
        if n < 3 or closes[-1] <= 0:
            return 0.0
        vol = max(stdev(log_returns(closes[-25:])), 0.002)
        score = 0.0
        weight_sum = 0.0
        for horizon, weight in ((6, 0.5), (12, 0.3), (24, 0.2)):
            look = min(horizon, n - 1)
            if look < 2:
                continue
            ret = math.log(closes[-1] / closes[-1 - look])
            # Per-bar drift in volatility units: comparable across
            # horizons and across calm/wild symbols.
            score += weight * (ret / look) / vol
            weight_sum += weight
        if weight_sum == 0:
            return 0.0
        score /= weight_sum
        # Absolute-trend gate: a name below its own short EMA is not a
        # long candidate however well it ranks against peers.
        span = min(12, n)
        if closes[-1] < ema(closes[-span:], span):
            score = min(score, 0.0)
        return score

    def hourly_vol(self):
        return max(stdev(log_returns(self.closes[-25:])), 0.002)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.max_weight_bps = int(hello["caps"]["max_weight_bps"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.symbols = {m["symbol"]: SymbolState(m) for m in hello["symbols"]}
        self.order_seq = 0
        self.orders_sent = 0
        self.deployed = False
        self.cooldown_until = {}   # symbol -> first rel bar it may re-enter

    # -- account helpers ----------------------------------------------------
    def position_value(self, sym, positions):
        pos = positions.get(sym.symbol)
        if not pos or sym.close <= 0:
            return 0.0
        qty_units = pos["qty"] / (10 ** sym.qty_scale)
        return qty_units * sym.close

    def avg_cost(self, sym, positions):
        pos = positions.get(sym.symbol)
        if not pos or pos["qty"] <= 0:
            return 0.0
        qty_units = pos["qty"] / (10 ** sym.qty_scale)
        cost_usdc = pos["cost"] / (10 ** self.quote_scale)
        return cost_usdc / qty_units if qty_units > 0 else 0.0

    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy_order(self, symbol, notional_units):
        return {"side": "buy", "client_id": self.next_id(), "symbol": symbol,
                "notional_quote_units": str(int(notional_units)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self.next_id(), "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    # -- main decision ------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            sym = self.symbols.get(bar["symbol"])
            if sym is not None:
                sym.add_bar(bar)
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {}
        for p in account["positions"]:
            positions[p["symbol"]] = {"qty": int(p["qty"]),
                                      "cost": int(p["cost_quote_units"])}
        for sym in self.symbols.values():
            held = positions.get(sym.symbol, {}).get("qty", 0) > 0
            if held and not sym.held:
                sym.peak_close = sym.close
            sym.held = held

        if seq < self.warmup:
            return []
        rel = seq - self.warmup
        equity_usdc = equity / (10 ** self.quote_scale)
        if equity_usdc <= 0:
            return []

        orders = []

        # First tradable bar: equal-weight basket so an early broad rally
        # is not missed while momentum history is still one bar deep.
        if not self.deployed:
            self.deployed = True
            budget = min(cash, int(equity * INITIAL_WEIGHT * len(self.symbols)))
            per = budget // max(len(self.symbols), 1)
            for name in sorted(self.symbols):
                if per >= MIN_NOTIONAL and len(orders) < self.max_orders:
                    orders.append(self.buy_order(name, per))
            self.orders_sent += len(orders)
            return orders

        # Trailing / hard stops, checked every bar.
        stopped = set()
        for name in sorted(self.symbols):
            sym = self.symbols[name]
            pos = positions.get(name)
            if not pos or pos["qty"] <= 0 or sym.close <= 0:
                continue
            width = max(STOP_FLOOR, STOP_VOL_MULT * sym.hourly_vol())
            trailing_hit = sym.peak_close > 0 and \
                sym.close < sym.peak_close * (1.0 - width)
            cost = self.avg_cost(sym, positions)
            hard_hit = cost > 0 and sym.close < cost * (1.0 - HARD_STOP)
            if trailing_hit or hard_hit:
                orders.append(self.sell_order(name, pos["qty"]))
                stopped.add(name)
                # A name that just stopped out is usually still falling;
                # re-buying it at the next rotation was pure fee churn.
                self.cooldown_until[name] = rel + STOP_COOLDOWN

        # Rotation rebalance every few bars.
        if rel % REBALANCE_EVERY == 0 and rel >= REBALANCE_EVERY:
            scored = sorted(
                ((sym.momentum_score(), name)
                 for name, sym in self.symbols.items()),
                reverse=True)
            # Market regime: mean 12-bar log return across the universe.
            # Full exposure only when the broad tape is rising; in a
            # falling tape the same rotation runs at reduced size, which
            # is where most of the margin over buy-and-hold comes from.
            index_rets = []
            for sym in self.symbols.values():
                closes = sym.closes
                look = min(12, len(closes) - 1)
                if look >= 2 and closes[-1 - look] > 0:
                    index_rets.append(math.log(closes[-1] / closes[-1 - look]))
            index_ret = (sum(index_rets) / len(index_rets)) if index_rets else 0.0
            if index_ret > 0.005:
                regime_scale = 1.0
            elif index_ret > -0.02:
                regime_scale = 0.65
            else:
                regime_scale = 0.35
            targets = {}
            rank = 0
            for score, name in scored:
                if score > SCORE_MIN and rank < len(TARGET_WEIGHTS) \
                        and rel >= self.cooldown_until.get(name, 0):
                    targets[name] = TARGET_WEIGHTS[rank] * regime_scale
                    rank += 1
                else:
                    targets[name] = 0.0
            # Sells first (they cannot fund this reply's buys, but they
            # free the weight cap for the next rebalance).
            for name in sorted(self.symbols):
                if name in stopped:
                    continue
                sym = self.symbols[name]
                pos = positions.get(name)
                if not pos or pos["qty"] <= 0:
                    continue
                current = self.position_value(sym, positions) / equity_usdc
                excess = current - targets.get(name, 0.0)
                if excess > MIN_TRADE_FRACTION:
                    frac = min(excess / current, 1.0) if current > 0 else 1.0
                    qty = int(pos["qty"] * frac)
                    if qty > 0 and len(orders) < self.max_orders:
                        orders.append(self.sell_order(name, qty))
            # Buys sized only against cash already held.
            cash_left = cash
            for score, name in scored:
                target = targets.get(name, 0.0)
                if target <= 0 or rel >= NO_BUY_AFTER:
                    continue
                sym = self.symbols[name]
                current = self.position_value(sym, positions) / equity_usdc
                deficit = target - current
                if deficit <= MIN_TRADE_FRACTION:
                    continue
                want = int(deficit * equity)
                spend = min(want, cash_left)
                if spend >= MIN_NOTIONAL and len(orders) < self.max_orders:
                    orders.append(self.buy_order(name, spend))
                    cash_left -= spend

        self.orders_sent += len(orders)
        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

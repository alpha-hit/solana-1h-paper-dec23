#!/usr/bin/env python3
"""Tidegate: a regime-gated hourly Solana paper-trading bot.

Protocol (bars-replay/v1, template solana-bars-1h): NDJSON on stdin and
stdout. The harness sends one ``hello`` naming the symbols, then a
``batch`` of hourly bars at a time; the bot answers each batch with one
``reply`` holding its ``orders``, until ``done``. Paper money only: no
network, no wallet, no real trades. Python standard library only, fully
deterministic (sorted iteration, no clock, no randomness), so replaying
the same bars twice yields byte-identical order logs.

Three original concepts were drafted for this 72-hour forward window,
ranked by net PnL against a buy-and-hold gate, with one-bar fill lag
and a fee plus slippage on every side:

1. Pure cross-sectional momentum rotation (hold the top three 12h
   gainers, re-rank every few hours). Rejected: hourly crypto momentum
   whipsaws, rotation churns fees, and similar boards show momentum
   books finishing deep negative while a few patient books win.
2. Pure capitulation ladder (only buy names down hard from their high,
   in tranches). Rejected alone: it sits in cash through a steady
   grind upward and then cannot beat buy-and-hold, which is exactly
   when the gate is hardest to clear.
3. Tidegate (chosen): a target-weight book recomputed from two
   sleeves -- trend participation when breadth is healthy, capitulation
   reclaim when a name has washed out and turned green -- with entries
   only on a three-bar cadence, risk exits checked every bar, weights
   scaled by each name's realised hourly volatility, and a drawdown
   brake far inside the guardrail. Cash is a deliberate position when
   breadth collapses; exposure is fullest when the tape confirms.

Risk controls: at most five names, none above 22% of equity, total
exposure capped by regime, staged first tranche for capitulation
entries, -4.5% hard cut, trailing exit once a gain is banked, time
stop on stale seats, per-name cooldown after every exit, a no-trade
band so noise never churns fees, and order size capped by quoted
depth. Only closes already seen are used: no lookahead anywhere.
"""
import json
import math
import sys

MAX_NAMES = 5
WEIGHT_CAP = 0.22
MAX_ORDERS = 12
SLIPPAGE_BPS = 100
MIN_NOTIONAL = 1_000_000       # 1 USDC in quote units (scale 6)
REBALANCE_EVERY = 3            # bars between entry decisions
NO_TRADE_BAND = 0.04           # weight gap worth paying fees for
HARD_CUT = -0.045
HARVEST = 0.07                 # capitulation seats bank here
TRAIL_ARM = 0.035              # gain that arms the trailing exit
TRAIL_GAP = 0.03               # fall from peak that fires it
TIME_STOP = 30                 # bars before a stale seat is freed
COOLDOWN = 4                   # bars before re-entering an exited name
CUT_COOLDOWN = 8               # longer after a hard cut
BRAKE_SOFT = 0.12              # drawdown: halve new exposure
BRAKE_HARD = 0.16              # drawdown: exit all, cool down


def window_return(closes, span):
    """Return over the last ``span`` bars, or all history if shorter."""
    if len(closes) < 2:
        return 0.0
    base = closes[-1 - span] if len(closes) > span else closes[0]
    return closes[-1] / base - 1.0 if base > 0 else 0.0


def ema(closes, span):
    if not closes:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = closes[0]
    for value in closes[1:]:
        acc = value * k + acc * (1.0 - k)
    return acc


def drawdown_from_high(closes, span=36):
    window = closes[-span:]
    if not window or max(window) <= 0:
        return 0.0
    return 1.0 - closes[-1] / max(window)


def hourly_vol(closes, span=24):
    """Stdev of hourly log returns over the recent window."""
    recent = closes[-(span + 1):]
    if len(recent) < 4:
        return 0.012
    rets = [math.log(b / a) for a, b in zip(recent, recent[1:])
            if a > 0 and b > 0]
    if len(rets) < 3:
        return 0.012
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.003, math.sqrt(var))


def turned_green(closes):
    """Latest bar up, and closing off the recent floor."""
    if len(closes) < 2:
        return False
    if len(closes) < 4:
        return closes[-1] > closes[-2]
    return closes[-1] > closes[-2] and closes[-1] > min(closes[-4:]) * 1.001


class Tidegate:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.closes = {}
        self.depth = {}
        self.counter = 0
        self.orders_sent = 0
        self.peak_equity = None
        self.brake_until = -1
        # Per-name seat state, keyed by symbol.
        self.seat_since = {}
        self.seat_entry = {}
        self.seat_peak = {}
        self.seat_weight = {}
        self.seat_kind = {}        # "trend" | "washout" | "starter"
        self.cool_until = {}

    # -- plumbing ----------------------------------------------------
    def next_id(self, seq):
        self.counter += 1
        return "t%d-%d" % (seq, self.counter)

    def held_value(self, pos):
        """Position value in quote units at the latest seen close."""
        sym = pos["symbol"]
        hist = self.closes.get(sym) or []
        if not hist or hist[-1] <= 0:
            return float(pos.get("cost_quote_units", 0))
        qty = int(pos["qty"]) / (10 ** self.qty_scale.get(sym, 0))
        price = hist[-1] / (10 ** self.price_scale.get(sym, 0))
        return qty * price * (10 ** self.quote_scale)

    def breadth(self):
        """Share of names whose fast EMA sits above the slow EMA."""
        seen = [s for s in self.symbols if len(self.closes.get(s, [])) >= 6]
        if not seen:
            return 0.5
        up = sum(1 for s in seen
                 if ema(self.closes[s], 6) > ema(self.closes[s], 18))
        return up / len(seen)

    def sol_rolling_over(self):
        sol = self.closes.get("SOL") or []
        if len(sol) < 6:
            return False
        return window_return(sol, 8) < -0.025 and sol[-1] < ema(sol, 8)

    # -- candidate ranking -------------------------------------------
    def rank_candidates(self, seq):
        """Ranked (symbol, weight, kind) the book wants to hold."""
        breadth = self.breadth()
        weak = self.sol_rolling_over()
        # Late in a quiet run, ease thresholds so the minimum-trade
        # guardrail is met by real signals, not forced churn early.
        ease = 0.012 if (seq >= 42 and self.orders_sent < 10) else 0.0
        wash_floor = 0.055 + (0.02 if breadth < 0.3 else 0.0) - ease
        regime_cap = 0.55 if (breadth < 0.3 or weak) else 0.96

        washouts, trends = [], []
        for sym in self.symbols:
            closes = self.closes.get(sym, [])
            if len(closes) < 5 or seq <= self.cool_until.get(sym, -1):
                continue
            dip = drawdown_from_high(closes)
            r12 = window_return(closes, 12)
            r24 = window_return(closes, 24)
            vol_scale = min(1.15, max(0.55, 0.012 / hourly_vol(closes)))
            if (turned_green(closes) and dip >= wash_floor
                    and (r24 <= -0.02 or r12 <= -0.02)):
                # Deeper washout, fuller seat; calm names size up.
                weight = (0.15 + 0.9 * (dip - wash_floor)) * vol_scale
                if weak:
                    weight *= 0.7
                score = dip + max(0.0, -r24)
                washouts.append((-score, sym,
                                 min(WEIGHT_CAP, weight), "washout"))
            elif (breadth >= 0.4 and not weak and dip <= 0.05
                    and r12 >= 0.008 - ease
                    and ema(closes, 6) > ema(closes, 18)):
                weight = (0.16 + 0.12 * max(0.0, breadth - 0.4)) * vol_scale
                trends.append((-r12, sym,
                               min(WEIGHT_CAP, weight), "trend"))
        washouts.sort()
        trends.sort()
        ranked = [(s, w, k) for _n, s, w, k in washouts[:4]]
        ranked += [(s, w, k) for _n, s, w, k in trends[:4]]
        return ranked, regime_cap

    def starter_basket(self):
        """Exposure for the first bars, before lookbacks exist.

        SOL first when present (the template's anchor), then the
        strongest names so far; equal modest seats, replaced as real
        signals form. Sitting in cash for a day of a 72-bar window
        forfeits the buy-and-hold race before it starts.
        """
        scored = []
        for sym in self.symbols:
            closes = self.closes.get(sym, [])
            if closes:
                scored.append((-window_return(closes, 4), sym))
        scored.sort()
        picks = []
        if "SOL" in self.symbols:
            picks.append("SOL")
        for _n, sym in scored:
            if sym not in picks:
                picks.append(sym)
            if len(picks) >= 4:
                break
        return [(sym, 0.19, "starter") for sym in picks[:4]]

    # -- decision ------------------------------------------------------
    def decide(self, batch):
        seq = int(batch.get("seq", 0))
        account = batch.get("account", {})
        equity = float(account.get("equity_quote_units", 0))
        cash = float(account.get("cash_quote_units", 0))
        positions = {p["symbol"]: p for p in account.get("positions", [])}
        if equity <= 0:
            return []

        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        orders = []

        def sell(sym, fraction=1.0):
            pos = positions.get(sym)
            if not pos:
                return
            qty = int(int(pos["qty"]) * fraction)
            if qty <= 0:
                return
            orders.append({
                "side": "sell",
                "client_id": self.next_id(seq),
                "symbol": sym,
                "qty": str(qty),
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            if fraction >= 1.0:
                positions.pop(sym, None)
                for store in (self.seat_since, self.seat_entry,
                              self.seat_peak, self.seat_weight,
                              self.seat_kind):
                    store.pop(sym, None)
                self.cool_until[sym] = seq + COOLDOWN

        # Drawdown brake: leave well inside the guardrail, then wait.
        if drawdown >= BRAKE_HARD and positions:
            for sym in sorted(list(positions)):
                sell(sym)
                self.cool_until[sym] = seq + CUT_COOLDOWN
            self.brake_until = seq + CUT_COOLDOWN
            self.peak_equity = equity
            self.orders_sent += len(orders)
            return orders[:MAX_ORDERS]
        if seq <= self.brake_until:
            return []

        # Risk exits, checked every bar regardless of cadence.
        for sym in sorted(list(positions)):
            closes = self.closes.get(sym) or []
            if not closes:
                continue
            last = closes[-1]
            self.seat_peak[sym] = max(self.seat_peak.get(sym, last), last)
            entry = self.seat_entry.get(sym)
            if entry is None:
                # A seat we did not open: adopt a real one at the
                # current close; ignore dust from rounded fills.
                if self.held_value(positions[sym]) < 0.02 * equity:
                    continue
                self.seat_since[sym] = seq
                self.seat_entry[sym] = last
                self.seat_weight.setdefault(sym, 0.15)
                self.seat_kind.setdefault(sym, "trend")
                continue
            gain = last / entry - 1.0 if entry > 0 else 0.0
            held = seq - self.seat_since.get(sym, seq)
            kind = self.seat_kind.get(sym, "trend")
            peak = self.seat_peak[sym]
            if gain <= HARD_CUT:
                sell(sym)
                self.cool_until[sym] = seq + CUT_COOLDOWN
            elif held < 2:
                continue
            elif kind == "washout" and gain >= HARVEST:
                sell(sym)
            elif peak > entry * (1.0 + TRAIL_ARM) \
                    and last < peak * (1.0 - TRAIL_GAP):
                sell(sym)
            elif held >= TIME_STOP and gain < 0.01:
                sell(sym)
            elif kind == "starter" and held >= 8 and gain < 0.004:
                sell(sym)      # weak starters hand over to real signals
            elif kind == "starter" and held >= 14:
                # A starter that earned its seat graduates to a trend
                # seat instead of a forced sale and rebuy round trip.
                self.seat_kind[sym] = "trend"
            elif kind == "trend" and len(closes) >= 8 \
                    and ema(closes, 6) < ema(closes, 18) \
                    and window_return(closes, 8) < 0 and gain < 0.008:
                sell(sym)
            elif kind == "washout" and drawdown_from_high(closes) < 0.01 \
                    and gain > 0.02:
                sell(sym)      # washout recovered: bank the rebound

        # Entries only on cadence (or to open / refill an empty book),
        # so hourly noise cannot churn fees between decisions.
        # No fresh seats in the last bars of the 72-bar window: a new
        # entry there pays both sides' fees with no time to earn them
        # back. Existing seats still get their hourly risk exits.
        on_cadence = seq < 66 and (seq % REBALANCE_EVERY == 0 or seq < 2
                                   or not positions)
        if on_cadence:
            ranked, regime_cap = self.rank_candidates(seq)
            if not ranked and not positions and seq < 6:
                ranked = self.starter_basket()
                regime_cap = 0.96
            desired = {}
            for sym in positions:
                if sym in self.seat_weight:
                    desired[sym] = self.seat_weight[sym]
                elif self.held_value(positions[sym]) >= 0.02 * equity:
                    desired[sym] = 0.15
            for sym, weight, kind in ranked:
                if sym in desired or len(desired) >= MAX_NAMES:
                    continue
                desired[sym] = weight
                if sym not in positions:
                    closes = self.closes.get(sym) or [0.0]
                    self.seat_since[sym] = seq
                    self.seat_entry[sym] = closes[-1]
                    self.seat_peak[sym] = closes[-1]
                    self.seat_weight[sym] = weight
                    self.seat_kind[sym] = kind
            total = sum(desired.values())
            if total > regime_cap:
                desired = {s: w * regime_cap / total
                           for s, w in desired.items()}
            if drawdown >= BRAKE_SOFT:
                desired = {s: w * 0.5 for s, w in desired.items()}

            # Trim seats that drifted far above target; buy the gaps.
            spent = 0.0
            for sym in sorted(desired, key=lambda s: (-desired[s], s)):
                if len(orders) >= MAX_ORDERS:
                    break
                pos = positions.get(sym)
                current = self.held_value(pos) / equity if pos else 0.0
                goal = desired[sym]
                if pos and current - goal > 0.08:
                    sell(sym, fraction=(current - goal) / current)
                    continue
                # Capitulation entries stage in: 60% first, the rest
                # on a later cadence if the seat survives.
                if self.seat_kind.get(sym) == "washout" \
                        and seq - self.seat_since.get(sym, seq) \
                        < REBALANCE_EVERY:
                    goal = min(goal, 0.6 * self.seat_weight.get(sym, goal))
                gap = goal - current
                if gap <= 0 or (pos and gap < NO_TRADE_BAND):
                    continue
                notional = gap * equity
                if notional < 0.02 * equity:
                    continue
                depth = self.depth.get(sym)
                if depth:
                    notional = min(notional, 0.03 * depth)
                notional = min(notional, max(0.0, cash - spent) * 0.995)
                if notional < MIN_NOTIONAL:
                    continue
                spent += notional
                orders.append({
                    "side": "buy",
                    "client_id": self.next_id(seq),
                    "symbol": sym,
                    "notional_quote_units": str(int(notional)),
                    "max_slippage_bps": SLIPPAGE_BPS,
                })

        self.orders_sent += len(orders)
        return orders[:MAX_ORDERS]

    # -- protocol ------------------------------------------------------
    def handle(self, msg):
        kind = msg.get("type")
        if kind == "hello":
            self.quote_scale = int(msg.get("capital", {}).get("quote_scale", 6))
            for entry in msg.get("symbols", []):
                sym = entry["symbol"]
                if sym not in self.symbols:
                    self.symbols.append(sym)
                self.price_scale[sym] = int(entry.get("price_scale", 0))
                self.qty_scale[sym] = int(entry.get("qty_scale", 0))
                self.closes.setdefault(sym, [])
            return None
        if kind == "batch":
            for bar in msg.get("bars", []):
                sym = bar["symbol"]
                if sym not in self.closes:
                    self.closes[sym] = []
                    self.symbols.append(sym)
                self.closes[sym].append(float(int(bar["c"])))
                depths = bar.get("c_depth") or []
                if depths:
                    self.depth[sym] = float(int(depths[0]))
            return {"type": "reply", "seq": int(msg.get("seq", 0)),
                    "orders": self.decide(msg)}
        return None


def main():
    bot = Tidegate()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        if msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()

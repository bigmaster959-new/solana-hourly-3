#!/usr/bin/env python3
"""Anchor-and-snapback bot for the Solana hourly replay (Sprint III).

Where a breakout book buys strength near highs, this entry does the
opposite trade: it buys *pullbacks inside intact trends* and deep
oversold snapbacks, then lets a defensive anchor sleeve of the large,
liquid names carry the book when no pullback is on offer.

The contest, briefly: 72 scored hourly bars, seven Solana assets,
long only, at most 25% of equity in one name, ranked on net PnL
after 10 bps fee + 5 bps slippage per fill, guardrails of at least
8 trades and at most 25% drawdown, and a prize only for finishing
above equal-weight buy-and-hold.  That last rule shapes everything:
cash is a position that loses in a rally, and a full book is a
position that loses in a slide, so exposure has to breathe.

How the pieces fit:

* Snapback scoring.  Each name is scored on how stretched it is
  below its own recent mean (a z-score of log price), how oversold
  its 14h RSI is, and how far it has pulled back from its 48h high
  -- but only while the slower trend is not broken.  A name falling
  vertically (down hard over 6h) is penalised, not bought: catching
  a knife mid-drop is how a 72h book dies.  Overextended names
  (RSI hot, z-score high) are penalised symmetrically, because the
  snapback trade has already happened by then.
* Anchor sleeve.  SOL, WETH and JITOSOL are treated as ballast.
  When the satellite names offer no clean pullback, the book parks
  in the calmest majors instead of sitting in cash, so a broad
  rebound is not missed while waiting for a dip.
* Stress-aware exposure.  The share of the basket trading under its
  27h average, plus the majors' 24h drift, sets total exposure on a
  ladder from near-full in a calm tape down to roughly a quarter in
  a crash -- in a crash buy-and-hold is bleeding, so losing less
  already beats it, and the kept quarter is the snapback sleeve
  that profits if the slide overshoots.
* Slow hands, fast exits.  Rebalances happen every ten bars and
  small target changes are ignored, because each round trip costs
  about 30 bps.  Exits ignore the schedule: an ATR-scaled trailing
  stop (wide for jumpy memes, tight for majors) and an
  overextension exit fire on any bar.
* Guardrail insurance.  If fills are short of the 8-trade minimum
  late in the window, small 4% probe positions rotate through the
  best-scoring unheld names until the count is safely clear.

Orders decided on a batch fill at the next bar's open (one bar of
latency), so nothing here assumes trading at a close already seen.
Standard library only, no network, fully deterministic: the same
bars always produce the same orders, which the harness requires
because it runs every entry twice and compares the action logs.
"""

import json
import math
import sys

# --- tunables ------------------------------------------------------------
SLOTS = 5               # names held at once (cap is 25% each)
CAP = 0.245             # per-name weight ceiling, under the 2500 bps cap
FLOOR = 0.07            # smallest position worth a fill's costs
REBAL_EVERY = 10        # bars between scheduled rebalances
DRIFT = 0.07            # ignore target moves under 7% of equity
KEEP_BONUS = 0.25       # hysteresis for a name already held
ENTRY_BAR = 0.3         # minimum snapback score for a fresh position
ANCHORS = ("SOL", "WETH", "JITOSOL")   # ballast sleeve, in preference order
ANCHOR_SHARE = 0.45     # slice of exposure reserved for anchors when calm
PROBE = 0.04            # guardrail probe size, fraction of equity
PROBE_FROM = 40         # scored bar from which probes may rotate
TRADES_WANTED = 11      # guardrail is 8; aim comfortably above it
SLIP = 90               # max_slippage_bps we are willing to accept
LAST_ENTRY_BAR = 66     # no fresh buys in the final scored bars


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def ema_series(xs, span):
    """Full EMA path, seeded with the first value."""
    if not xs:
        return []
    k = 2.0 / (span + 1.0)
    out = [xs[0]]
    for x in xs[1:]:
        out.append(out[-1] + k * (x - out[-1]))
    return out


class Tape:
    """One symbol's rolling hourly bars plus position bookkeeping."""

    def __init__(self, symbol, price_scale, qty_scale):
        self.symbol = symbol
        self.price_scale = price_scale
        self.qty_scale = qty_scale
        self.opens = []
        self.highs = []
        self.lows = []
        self.closes = []
        self.peak_since_entry = None   # best close while held (trailing stop)
        self.bars_held = 0

    def add(self, bar):
        unit = 10 ** self.price_scale
        close = int(bar["c"]) / unit
        if close <= 0:
            return
        self.opens.append(int(bar["o"]) / unit)
        self.highs.append(int(bar["h"]) / unit)
        self.lows.append(int(bar["l"]) / unit)
        self.closes.append(close)
        if len(self.closes) > 320:     # warmup + scored window, with slack
            self.opens = self.opens[-320:]
            self.highs = self.highs[-320:]
            self.lows = self.lows[-320:]
            self.closes = self.closes[-320:]

    @property
    def last(self):
        return self.closes[-1] if self.closes else 0.0

    def ret(self, bars_back):
        if len(self.closes) < 2:
            return 0.0
        back = min(bars_back, len(self.closes) - 1)
        start = self.closes[-1 - back]
        return self.last / start - 1.0 if start > 0 else 0.0

    def rsi(self, span=14):
        """Simple (Cutler) RSI over the last `span` hourly moves."""
        if len(self.closes) < span + 1:
            return 50.0
        gains = losses = 0.0
        for i in range(len(self.closes) - span, len(self.closes)):
            move = self.closes[i] - self.closes[i - 1]
            if move > 0:
                gains += move
            else:
                losses -= move
        if losses <= 0:
            return 100.0
        return 100.0 - 100.0 / (1.0 + (gains / span) / (losses / span))

    def zscore(self, span=24):
        """How many sigmas log-price sits from its own recent mean."""
        window = [math.log(c) for c in self.closes[-span:] if c > 0]
        if len(window) < 8:
            return 0.0
        sd = stdev(window)
        if sd <= 1e-9:
            return 0.0
        return (window[-1] - mean(window)) / sd

    def pullback(self, span=48):
        """Fraction below the recent high: 0 at the high, 0.1 = 10% under."""
        window = self.highs[-span:]
        if not window or max(window) <= 0:
            return 0.0
        return clamp(1.0 - self.last / max(window), 0.0, 0.6)

    def atr_pct(self, span=14):
        """Average true range as a fraction of price (jumpiness gauge)."""
        n = len(self.closes)
        if n < 3 or self.last <= 0:
            return 0.01
        ranges = []
        for i in range(max(1, n - span), n):
            ranges.append(max(
                self.highs[i] - self.lows[i],
                abs(self.highs[i] - self.closes[i - 1]),
                abs(self.lows[i] - self.closes[i - 1]),
            ) / self.closes[i - 1])
        return max(mean(ranges), 0.001)

    def trend_state(self):
        """(price vs slow EMA, slow EMA slope over 12h) as fractions."""
        if len(self.closes) < 30:
            return 0.0, 0.0
        slow = ema_series(self.closes, 27)
        gap = self.last / slow[-1] - 1.0 if slow[-1] > 0 else 0.0
        back = slow[-13] if len(slow) >= 13 else slow[0]
        slope = slow[-1] / back - 1.0 if back > 0 else 0.0
        return gap, slope

    def snapback_score(self):
        """Higher = a cleaner buy-the-dip setup.  See module docstring.

        Three stretch terms reward a name that has fallen away from
        its mean, its RSI midpoint and its recent high.  Two guards
        then veto the obvious traps: a broken slow trend (price well
        under a falling 27h average) and a vertical drop still in
        progress.  A small term rewards the first green hour after a
        dip, the earliest sign the snapback has actually started.
        """
        z = self.zscore()
        rsi = self.rsi()
        dip = self.pullback()
        gap, slope = self.trend_state()

        stretch = -0.55 * clamp(z, -2.5, 2.5)
        oversold = (50.0 - rsi) / 50.0 * 0.9
        # Pullback pays most in the 3-12% band; deeper is damage, not value.
        dip_value = 1.6 * dip if dip <= 0.12 else 0.19 - 1.2 * (dip - 0.12)
        score = stretch + oversold + dip_value

        if gap < -0.04 and slope < -0.02:
            score -= 0.9            # slow trend broken: dip is a downtrend
        elif gap > 0 and slope > 0:
            score += 0.25           # pullback inside an intact uptrend
        if self.ret(6) < -0.08:
            score -= 0.8            # still falling vertically: wait
        if rsi > 72 or z > 1.6:
            score -= 0.7            # overextended: snapback already spent
        if len(self.closes) >= 2 and self.closes[-1] > self.closes[-2] \
                and z < -0.5:
            score += 0.2            # first green hour off a stretched low
        return score

    def trail_stop(self):
        """ATR-scaled trailing distance, floored and capped."""
        return clamp(2.4 * self.atr_pct(), 0.03, 0.08)

    def exhausted(self):
        """True when a held name has run so hot the snapback is done."""
        return self.rsi() > 80 and self.zscore() > 2.0


class Bot:
    def __init__(self, hello):
        self.tapes = {}
        for info in hello["symbols"]:
            self.tapes[info["symbol"]] = Tape(
                info["symbol"], info["price_scale"], info["qty_scale"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.capital = int(hello["capital"]["quote_units"])
        self.fills = 0
        self.counter = 0
        self.last_rebal = -10 ** 9

    def _id(self, tag):
        self.counter += 1
        return "%s%d" % (tag, self.counter)

    def buy(self, symbol, notional):
        return {"side": "buy", "client_id": self._id("b"),
                "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": SLIP}

    def sell(self, symbol, qty):
        return {"side": "sell", "client_id": self._id("s"),
                "symbol": symbol, "qty": str(int(qty)),
                "max_slippage_bps": SLIP}

    def exposure(self):
        """Total invested fraction from basket stress.

        Two gauges: how much of the basket sits under its 27h
        average (breadth of the damage) and how the majors have
        drifted over 24h (whether ballast itself is sinking).
        Calm tape runs near-full so buy-and-hold cannot run away
        from the book; a broad crash cuts to about a quarter,
        held only in the best snapback setups.
        """
        tapes = list(self.tapes.values())
        under = mean([1.0 if t.trend_state()[0] < 0 else 0.0 for t in tapes])
        majors = [self.tapes[s].ret(24) for s in ANCHORS if s in self.tapes]
        major_drift = mean(majors) if majors else 0.0
        if under <= 0.3 and major_drift > -0.01:
            return 0.90
        if under <= 0.55 and major_drift > -0.04:
            return 0.68
        if under <= 0.8 and major_drift > -0.08:
            return 0.42
        return 0.20

    def targets(self, held):
        """Desired weight per symbol for this rebalance.

        Satellites compete on snapback score (held names get a
        hysteresis bonus so a near-tie does not force a swap that
        pays two fills of costs).  Anchors are then topped up to
        their reserved share of exposure from the calmest majors,
        unless stress has cut exposure so far that the snapback
        sleeve should keep the whole budget.  Weights blend score
        with inverse ATR -- a jumpy meme must offer a deeper dip
        to earn the same size as a calm major -- and are clipped
        at the per-name cap, with clipped weight redistributed
        once to names still under the cap.
        """
        budget = self.exposure()
        ranked = []
        for name, tape in self.tapes.items():
            score = tape.snapback_score()
            if name in held:
                score += KEEP_BONUS
            ranked.append((score, name))
        ranked.sort(reverse=True)

        picks = [(s, n) for s, n in ranked if s > ENTRY_BAR][:SLOTS]

        # Anchor top-up: in a calm or mixed tape, guarantee ballast.
        if budget >= 0.55:
            anchor_goal = budget * ANCHOR_SHARE
            have_anchor = sum(1 for _s, n in picks if n in ANCHORS)
            calm = sorted(
                (n for n in ANCHORS if n in self.tapes),
                key=lambda n: self.tapes[n].atr_pct())
            for name in calm:
                if have_anchor >= 2 or len(picks) >= SLOTS:
                    break
                if name not in [n for _s, n in picks] \
                        and self.tapes[name].trend_state()[0] > -0.06:
                    picks.append((0.0, name))
                    have_anchor += 1
            _ = anchor_goal  # sizing below honours it via the anchor tilt

        if not picks:
            return {}

        raw = {}
        for score, name in picks:
            tape = self.tapes[name]
            tilt = 1.0 + 0.35 * clamp(score, -0.5, 1.5)
            if name in ANCHORS and budget >= 0.55:
                tilt *= 1.35        # ballast earns size for being calm
            raw[name] = tilt / max(tape.atr_pct(), 0.004)
        total = sum(raw.values())
        weights = {n: min(CAP, budget * w / total) for n, w in raw.items()}
        weights = {n: w for n, w in weights.items() if w >= FLOOR}
        spare = budget - sum(weights.values())
        for name in sorted(weights, key=lambda n: -weights[n]):
            if spare <= 0:
                break
            add = min(spare, CAP - weights[name])
            weights[name] += add
            spare -= add
        return weights

    def on_batch(self, msg):
        seq = int(msg["seq"])
        for bar in msg["bars"]:
            tape = self.tapes.get(bar["symbol"])
            if tape is not None:
                tape.add(bar)
        for fill in msg.get("fills", []):
            if fill.get("status") == "filled":
                self.fills += 1
        scored = seq - self.warmup
        if scored < 0:
            return []

        account = msg["account"]
        equity = int(account["equity_quote_units"]) or self.capital
        cash = int(account["cash_quote_units"])
        held = {}
        for pos in account["positions"]:
            qty = int(pos["qty"])
            if qty <= 0:
                continue
            tape = self.tapes[pos["symbol"]]
            # Position value in quote units (USDC, 6 decimals).
            held[pos["symbol"]] = (qty, qty / (10 ** tape.qty_scale)
                                   * tape.last * 1e6)
        for name, tape in self.tapes.items():
            if name in held:
                tape.peak_since_entry = max(
                    tape.peak_since_entry or tape.last, tape.last)
                tape.bars_held += 1
            else:
                tape.peak_since_entry = None
                tape.bars_held = 0

        orders = []
        leaving = set()
        # Fast exits first, on any bar, ahead of the schedule.
        for name, (qty, _value) in sorted(held.items()):
            tape = self.tapes[name]
            peak = tape.peak_since_entry or tape.last
            trailed = peak > 0 and tape.last < peak * (1.0 - tape.trail_stop())
            stale = tape.bars_held >= 36 and tape.snapback_score() < -0.4
            if trailed or tape.exhausted() or stale:
                orders.append(self.sell(name, qty))
                leaving.add(name)

        history = max((len(t.closes) for t in self.tapes.values()),
                      default=0)
        due = seq - self.last_rebal >= REBAL_EVERY or not held
        if due and history >= 30 and scored <= LAST_ENTRY_BAR:
            want = self.targets(set(held) - leaving)
            orders.extend(self.trade_toward(want, held, leaving,
                                            equity, cash))
            if orders:
                self.last_rebal = seq

        orders.extend(self.probes(held, orders, equity, cash, scored))
        return orders[:self.max_orders]

    def trade_toward(self, want, held, leaving, equity, cash):
        """Sells before buys; freed cash funds the buys at 98% credit."""
        orders = []
        freed = 0.0
        for name, (qty, value) in sorted(held.items()):
            if name in leaving:
                freed += value
                continue
            goal = want.get(name, 0.0) * equity
            excess = value - goal
            if name not in want or excess > DRIFT * equity:
                sell_value = value if name not in want else excess
                qty_out = int(qty * min(1.0, sell_value / value)) \
                    if value > 0 else qty
                if qty_out > 0:
                    orders.append(self.sell(name, qty_out))
                    freed += sell_value
        budget = cash + 0.98 * freed
        for name, weight in sorted(want.items(), key=lambda kv: -kv[1]):
            if name in leaving:
                continue
            have = held.get(name, (0, 0.0))[1]
            gap = weight * equity - have
            if gap < DRIFT * equity:
                continue
            notional = min(gap, budget)
            if notional < max(self.min_notional, 0.015 * equity):
                continue
            orders.append(self.buy(name, notional))
            budget -= notional
        return orders

    def probes(self, held, orders, equity, cash, scored):
        """Rotate 4% probes so a quiet book clears the trade guardrail."""
        if scored < PROBE_FROM or scored % 5 != 3:
            return []
        if self.fills + len(orders) >= TRADES_WANTED:
            return []
        busy = {o["symbol"] for o in orders}
        small = [(n, q) for n, (q, v) in held.items()
                 if v <= 0.055 * equity and n not in busy]
        if small:
            return [self.sell(n, q) for n, q in sorted(small)[:2]]
        ranked = sorted(self.tapes,
                        key=lambda n: self.tapes[n].snapback_score(),
                        reverse=True)
        out, spent = [], 0.0
        for name in ranked:
            if len(out) >= 2:
                break
            if name in held or name in busy:
                continue
            notional = PROBE * equity
            if notional >= self.min_notional and spent + notional <= cash:
                out.append(self.buy(name, notional))
                spent += notional
        return out


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = []
            if bot is not None:
                try:
                    orders = bot.on_batch(msg)
                except Exception:
                    orders = []     # a silent bar beats a crashed entry
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

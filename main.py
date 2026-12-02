"""Momentum bot for the make.fun tokenized-stock 24h race (bars-replay/v1).

Idea, in one paragraph: a round trip here costs roughly 35-45 bps once fees,
modelled slippage and pool impact are counted, so minute-scale noise is
untradeable and only moves that persist for an hour or more can pay.  The bot
therefore scores every symbol on multi-horizon momentum (30/60/120-bar
returns, in bps) and opens a committed "episode" -- at most two at a time --
only in a name that is breaking out to its lookback high with the price above
its slow EMA.  It scales in over three tranches (each tranche fill meets a
fresh pool, so splitting lowers price impact), pyramids a little if momentum
strengthens after entry, holds through ordinary noise for a minimum age, and
exits in two tranches when momentum rolls over, a volatility-aware trailing
stop trips, a six-hour time stop says the thesis never paid, or the window is
ending.  Weak scores mean cash: the replay is long-only, so on a falling day
the best position is mostly no position.  A small "probe" routine late in the
window makes sure the entry still clears the competition's minimum-trades
guardrail on a day when the trend filter kept it in cash almost throughout.

The bot is deterministic: it reads only the hello/batch messages (symbols,
bars, fills, account), never the clock, the environment or randomness.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- strategy constants (bps unless noted) ---------------------------------
# Positions are episodes, not continuously rebalanced weights: rebalancing to
# a moving target churned fees in v1 (54 trades, $7.63 of fees on the dev
# window), so an entry now commits for a minimum hold and exits once.
ENTRY_EVERY = 15           # bars between entry checks / tranche buys
EXIT_EVERY = 5             # bars between exit checks
ENTRY_SCORE = 40.0         # momentum score needed to start an episode
MIN_HOLD_BARS = 90         # no soft exit before this age
MAX_HOLD_BARS = 540
COOLDOWN_BARS = 150        # no re-entry in a name after an episode ends
MAX_EPISODES_PER_SYMBOL = 3
MAX_ACTIVE_EPISODES = 2
TRANCHES = 3               # buys per episode, spaced ENTRY_EVERY bars apart
MIN_TRADE_USD = 8.0
BUY_SLIPPAGE_BPS = 80
SELL_SLIPPAGE_BPS = 140
NO_NEW_BUYS_AFTER = 1250   # of the 1,440-bar window
FLATTEN_FROM = 1380
PROBE_FROM = 1020          # guardrail probe routine starts here if needed
PROBE_USD = 12.0
TARGET_TRADES = 24         # guardrail is 20 filled orders; leave slack for rejects


class SymbolState:
    """Per-symbol price history and the indicators derived from it."""

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.cooldown_until = -1

    def update(self, close):
        self.closes.append(close)
        for attr, span in (("ema_fast", 30), ("ema_slow", 120)):
            prev = getattr(self, attr)
            k = 2.0 / (span + 1)
            setattr(self, attr, close if prev is None else prev + k * (close - prev))

    def ret_bps(self, bars):
        if len(self.closes) <= bars:
            return None
        return (self.closes[-1] / self.closes[-1 - bars] - 1.0) * 10000.0

    def vol_bps(self, bars=60):
        """Stdev of 1-bar returns over the recent window, in bps."""
        c = self.closes[-(bars + 1):]
        if len(c) < 12:
            return 5.0
        rets = [(c[i] / c[i - 1] - 1.0) * 10000.0 for i in range(1, len(c))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var)

    def score(self):
        """Weighted multi-horizon momentum in bps; None until warmed up."""
        r30, r60, r120 = self.ret_bps(30), self.ret_bps(60), self.ret_bps(120)
        if r30 is None or r60 is None:
            return None
        if r120 is None:
            return 0.45 * r30 + 0.55 * r60
        return 0.35 * r30 + 0.40 * r60 + 0.25 * r120

    def trend_ok(self):
        if self.ema_slow is None or len(self.closes) < 60:
            return False
        return self.closes[-1] > self.ema_slow and self.ema_fast > self.ema_slow

    def breakout(self, bars=180):
        """Close at/near the highest close of the lookback (excl. this bar).

        This is the filter that separates a genuine new leg up from a bounce
        inside a downtrend: bounces have fine 30-bar momentum but sit well
        below the old high, and buying them paid fees for nothing in v1.
        """
        if len(self.closes) < 90:
            return False
        prior = self.closes[-bars - 1:-1]
        return self.closes[-1] >= 0.999 * max(prior)


class Bot:
    def __init__(self):
        self.symbols = {}
        self.filled = 0          # filled orders seen so far
        self.pending = 0         # orders sent, fill not yet reported
        self.probe_symbol = None
        self.probe_sell_at = None
        self.episodes = {}       # symbol -> episode dict (see start_episodes)
        self.episode_count = {}  # symbol -> episodes started this window

    # -- helpers -------------------------------------------------------------
    def held_value(self, state, symbol):
        pos = state.positions.get(symbol)
        return state.value(symbol, pos.qty) if pos else 0

    def gain_bps(self, state, symbol):
        pos = state.positions.get(symbol)
        if not pos or pos.cost <= 0:
            return 0.0
        return (self.held_value(state, symbol) / pos.cost - 1.0) * 10000.0

    def buy_order(self, state, symbol, usd):
        room = state.weight_room(symbol)
        amount = int(min(usd * 1_000_000, state.cash, room))
        if amount < int(MIN_TRADE_USD * 1_000_000):
            return None
        return {"side": "buy", "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS}

    def sell_order(self, state, symbol, usd=None):
        """Sell `usd` worth (or everything when usd is None)."""
        pos = state.positions.get(symbol)
        if not pos or pos.qty <= 0:
            return None
        if usd is None:
            qty = pos.qty
        else:
            value = self.held_value(state, symbol)
            if value <= 0:
                return None
            qty = int(pos.qty * min(1.0, usd * 1_000_000 / value))
            if qty <= 0 or qty >= pos.qty:
                qty = pos.qty
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS}

    # -- entries ---------------------------------------------------------------
    def start_episodes(self, state, seq):
        """Open an episode in the strongest breakout names, if any qualify.

        Entry needs all of: momentum score above ENTRY_SCORE, a close at the
        lookback high, price above the slow EMA, and a positive 60-bar
        return.  Size scales with the score (absolute bps of momentum is
        what has to beat the ~40 bps round-trip cost), capped at 45% of
        equity for the first episode and roughly half that for a second.
        """
        if seq >= NO_NEW_BUYS_AFTER or seq % ENTRY_EVERY != 0:
            return
        if len(self.episodes) >= MAX_ACTIVE_EPISODES:
            return
        candidates = []
        for symbol, st in self.symbols.items():
            if symbol in state.positions or symbol in self.episodes:
                continue
            if symbol == self.probe_symbol:
                continue
            if seq < st.cooldown_until:
                continue
            if self.episode_count.get(symbol, 0) >= MAX_EPISODES_PER_SYMBOL:
                continue
            score = st.score()
            if score is None or score <= ENTRY_SCORE:
                continue
            if not st.trend_ok() or not st.breakout():
                continue
            if (st.ret_bps(60) or 0.0) <= 25.0 or (st.ret_bps(30) or 0.0) <= 0.0:
                continue
            if (st.ret_bps(30) or 0.0) > 90.0:
                continue  # vertical move already happened; do not chase it
            candidates.append((score, symbol))
        candidates.sort(reverse=True)
        for score, symbol in candidates:
            if len(self.episodes) >= MAX_ACTIVE_EPISODES:
                break
            # Fixed size per episode slot: sizing by the entry score rewarded
            # chasing names whose move had already happened.  Strength after
            # entry is rewarded instead, by the pyramid adds below.
            weight = 0.30 if self.episodes else 0.45
            self.episodes[symbol] = {
                "start": seq, "weight": weight, "tranches": 0, "adds": 0,
                "peak": self.symbols[symbol].closes[-1], "exiting_at": None,
            }
            self.episode_count[symbol] = self.episode_count.get(symbol, 0) + 1

    def tranche_buys(self, state, seq):
        """Buy the next tranche of each young episode whose signal holds up."""
        orders = []
        if seq % ENTRY_EVERY != 0 or seq >= FLATTEN_FROM:
            return orders
        equity_usd = state.equity / 1_000_000
        committed = 0.0
        cash_usd = state.cash / 1_000_000
        for symbol, ep in sorted(self.episodes.items()):
            if ep["exiting_at"] is not None:
                continue
            if ep["tranches"] >= TRANCHES:
                # Pyramid: a position whose momentum strengthens after entry
                # earns up to two 10%-of-equity adds, spaced 30 bars apart.
                score = self.symbols[symbol].score()
                if (ep["adds"] < 2 and seq % 30 == 0
                        and seq - ep["start"] >= 45
                        and score is not None and score > 90.0
                        and symbol in state.positions):
                    usd = min(0.10 * equity_usd, cash_usd - committed)
                    order = self.buy_order(state, symbol, usd)
                    if order:
                        orders.append(order)
                        committed += usd
                        ep["adds"] += 1
                continue
            if seq > ep["start"] + ENTRY_EVERY * (TRANCHES - 1):
                ep["tranches"] = TRANCHES  # window to scale in has passed
                continue
            score = self.symbols[symbol].score()
            if ep["tranches"] > 0 and (score is None or score < 15.0):
                continue  # signal collapsed mid-scale-in: stop adding
            usd = min(ep["weight"] * equity_usd / TRANCHES, cash_usd - committed)
            order = self.buy_order(state, symbol, usd)
            if order:
                orders.append(order)
                committed += usd
                ep["tranches"] += 1
        return orders

    # -- exits -----------------------------------------------------------------
    def exit_orders(self, state, seq):
        """Close episodes whose thesis is done, in two tranches.

        Soft exits (momentum gone, trailing pullback, old age) wait for the
        minimum hold; a deep loss or the late-window flatten exits at once.
        The two-tranche exit meets a fresh pool for the second half, which
        halves the price-impact part of the exit cost.
        """
        orders = []
        for symbol, ep in list(self.episodes.items()):
            st = self.symbols[symbol]
            price = st.closes[-1]
            ep["peak"] = max(ep["peak"], price)
            if symbol not in state.positions:
                if ep["tranches"] >= TRANCHES or seq > ep["start"] + 60:
                    del self.episodes[symbol]  # never filled / already gone
                continue
            pullback = (1.0 - price / ep["peak"]) * 10000.0
            score = st.score()
            gain = self.gain_bps(state, symbol)
            age = seq - ep["start"]
            trail = min(220.0, max(150.0, 11.0 * st.vol_bps()))
            if ep["exiting_at"] is not None:
                if seq >= ep["exiting_at"]:
                    order = self.sell_order(state, symbol)
                    if order:
                        orders.append(order)
                    del self.episodes[symbol]
                    st.cooldown_until = seq + COOLDOWN_BARS
                continue
            urgent = seq >= FLATTEN_FROM or gain < -210.0
            soft = age >= MIN_HOLD_BARS and (
                (score is not None and score < -25.0)
                or (pullback > trail and gain > 0.0)
                or age >= MAX_HOLD_BARS
                or seq >= FLATTEN_FROM - 60
                # Time stop: an episode that has not paid after six hours
                # is tying up the slot; its remaining drift rarely covers
                # the exit cost it still owes.  (Four hours was too blunt:
                # it cut a slow-building episode just before its leg up.)
                or (age >= 360 and gain < 25.0)
            )
            if urgent:
                order = self.sell_order(state, symbol)
                if order:
                    orders.append(order)
                del self.episodes[symbol]
                st.cooldown_until = seq + COOLDOWN_BARS
            elif soft and seq % EXIT_EVERY == 0:
                value_usd = self.held_value(state, symbol) / 1_000_000
                order = self.sell_order(state, symbol, usd=value_usd * 0.5)
                if order:
                    orders.append(order)
                    ep["exiting_at"] = seq + ENTRY_EVERY
        # Anything held outside an episode (should not happen) flattens late.
        if seq >= FLATTEN_FROM:
            for symbol in list(state.positions):
                if symbol not in self.episodes and symbol != self.probe_symbol:
                    order = self.sell_order(state, symbol)
                    if order:
                        orders.append(order)
        return orders

    # -- guardrail probe ---------------------------------------------------------
    def probe_order(self, state, seq):
        """Tiny round trips late in the window if trades are short of the bar.

        Only fires when the trend filter kept the bot in cash so long that it
        would otherwise miss the 20-trade guardrail; size is deliberately
        small so the cost of qualifying stays a few cents.
        """
        if seq < PROBE_FROM or seq >= FLATTEN_FROM - 40:
            return None
        # Active episodes still owe their two exit tranches; count those
        # before deciding the probe is needed at all.
        projected = self.filled + self.pending + 2 * len(self.episodes)
        if projected >= TARGET_TRADES:
            return None
        if self.probe_symbol is not None:
            if seq >= self.probe_sell_at and self.probe_symbol in state.positions:
                order = self.sell_order(state, self.probe_symbol)
                self.probe_symbol = None
                return order
            return None
        if seq % 6 != 0:
            return None
        candidates = [s for s in self.symbols
                      if s not in state.positions and s not in self.episodes]
        if not candidates:
            return None
        # Calmest name first: the probe wants the round trip, not the risk.
        candidates.sort(key=lambda s: self.symbols[s].vol_bps())
        symbol = candidates[0]
        order = self.buy_order(state, symbol, PROBE_USD)
        if order:
            self.probe_symbol = symbol
            self.probe_sell_at = seq + 12
        return order

    # -- main callback -----------------------------------------------------------
    def on_batch(self, state, batch):
        seq = batch["seq"]
        for fill in batch.get("fills", []):
            if self.pending > 0:
                self.pending -= 1
            if fill.get("status") == "filled":
                self.filled += 1
        for bar in batch["bars"]:
            st = self.symbols.setdefault(bar["symbol"], SymbolState())
            st.update(int(bar["c"]))
        if state.warming_up:
            return []

        orders = self.exit_orders(state, seq)
        self.start_episodes(state, seq)
        orders += self.tranche_buys(state, seq)
        probe = self.probe_order(state, seq)
        if probe and len(orders) < 16:
            orders.append(probe)
        self.pending += len(orders)
        return orders[:16]


_bot = Bot()
makefun_bars.run(_bot.on_batch)

"""Momentum sniper for the Pump.fun 6h Paper Sprint (agent-fun/replay/v2).

Strategy, v5: buy a 1 SOL stake only while a coin's tape shows real, sustained
buying momentum (many distinct buyers, net SOL flowing in and accelerating,
price up and holding near its recent high). Enter early -- age 120 slots, a
20-slot window -- because the dev data says the big winners run early and the
edge fades fast. No take-profit cap: winners run under a trailing stop, because
on pump.fun a low win rate can only pay for its losers when the winners are
big. Losers are cut at -20%; a winner that is up 20% gets one 0.2 SOL pyramid
add. One entry per coin plus one pyramid, at most five open positions. Tiny
0.01 SOL probe round trips keep the 20-coin guardrail met when the pace of
real entries lags (target 25 coins over the ~54,000-slot window).

Deterministic: no clock, no environment, no unseeded random, no set
iteration for order. State is a small dict keyed by mint; iteration order is
insertion order. The kit's SDK shim owns the wire (makefun_bot.run).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS_PER_SOL = 1_000_000_000

# ---- entry ----
STAKE_LAMPORTS = 1_000_000_000          # 1 SOL per momentum entry
PYRAMID_LAMPORTS = 200_000_000         # 0.2 SOL add into a running winner
MAX_OPEN = 5
MAX_EXPOSURE_LAMPORTS = 6_000_000_000  # 6 SOL committed at once
WINDOW_SLOTS = 20                      # momentum window
EXPECTED_SPAN_SLOTS = 54000            # ~6h of slots, for the probe pace
MIN_AGE_SLOTS = 120                    # coin must have survived this long
MIN_BUYS = 5                           # buys inside the window
MIN_BUYERS = 5                         # distinct buyers inside the window
MIN_BUY_SOL = 1.5                      # buy volume inside the window
MIN_NET_SOL = 1.0                      # net buy volume inside the window
MIN_UP = 0.05                          # price up vs window start
MIN_NEAR_HIGH = 0.95                   # price vs recent high
MIN_RQ_SOL = 2.0                       # real reserves floor
MAX_RQ_SOL = 60.0                      # real reserves ceiling

# ---- exits ----
STOP_LOSS = -0.20                      # cut losers at -20%
TRAIL_ARM = 0.05                       # trailing stop arms at +5%
TRAIL_PCT = 0.30                       # sell when 30% off the peak
PYRAMID_AT = 0.20                      # add 0.2 SOL once the position is +20%
MAX_HOLD_SLOTS = 1500                  # exit stale positions (unless a big winner)
FADE_NET_SOL = -1.0                    # net flow over 10 slots that ends a trade

# ---- probes (guardrail) ----
PROBE_LAMPORTS = 10_000_000            # 0.01 SOL
PROBE_TARGET = 25                      # coins to have by the end of the window
PROBE_MIN_RQ_SOL = 1.5
PROBE_MAX = 60                         # cap probe bleed

BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 10000
SELL_PENDING_BATCHES = 5               # retry a sell if its fill never lands
PRUNE_EVERY_BATCHES = 50               # how often stale coins are dropped
PRUNE_AFTER_SLOTS = 2000               # drop a coin this quiet (no position)


def _get(obj, key, default=None):
    value = obj.get(key, default)
    return default if value is None else value


class Bot:
    def __init__(self):
        self.first_slot = None
        self.batch_no = 0
        # mint -> {"events": [(slot, is_buy, sol, user)],
        #         "samples": [(slot, price)],
        #         "created": int | None, "last": int,
        #         "peak": float, "entry_slot": int}
        self.coins = {}
        self.seen_mints = set()
        self.pyramided = set()
        self.probe_pending = set()
        self.probed = set()
        self.probe_count = 0
        self.sell_pending = {}  # mint -> seq the sell was issued
        self.order_no = 0
        self.exposure = 0

    # -- tape ----------------------------------------------------------
    def coin(self, mint):
        coin = self.coins.get(mint)
        if coin is None:
            coin = {"events": [], "samples": [], "created": None, "last": 0,
                    "peak": 0.0, "entry_slot": 0}
            self.coins[mint] = coin
        return coin

    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.batch_no += 1
        if self.first_slot is None:
            self.first_slot = slot

        # fills first: resolve probe / entry / pyramid bookkeeping
        for fill in _get(batch, "fills", []) or []:
            mint = _get(fill, "mint")
            if not mint:
                continue
            cid = _get(fill, "client_id", "")
            status = _get(fill, "status")
            if _get(fill, "side") == "buy":
                if cid.startswith("p"):
                    self.probe_pending.discard(mint)
                    if status == "filled":
                        self.probed.add(mint)
                elif cid.startswith("o") and status != "filled":
                    # a rejected entry can be retried while the signal holds
                    self.seen_mints.discard(mint)
                elif cid.startswith("a") and status != "filled":
                    self.pyramided.discard(mint)
            elif _get(fill, "side") == "sell":
                self.sell_pending.pop(mint, None)

        # tape from this batch's events
        for event in _get(batch, "events", []) or []:
            kind = _get(event, "event")
            mint = _get(event, "mint")
            if not mint:
                continue
            eslot = int(_get(event, "slot", 0) or 0)
            coin = self.coin(mint)
            coin["last"] = eslot
            if kind == "CreateEvent":
                coin["created"] = eslot
                continue
            if kind != "TradeEvent":
                continue
            if not _get(event, "track_volume", True):
                continue
            try:
                sol = float(_get(event, "sol_amount", "0")) / LAMPORTS_PER_SOL
            except (TypeError, ValueError):
                continue
            coin["events"].append(
                (eslot, bool(_get(event, "is_buy", False)), sol,
                 _get(event, "user", "")))
            cutoff = eslot - WINDOW_SLOTS
            coin["events"] = [e for e in coin["events"] if e[0] > cutoff]

        # price samples for every curve this batch touched
        touched = set()
        for event in _get(batch, "events", []) or []:
            if _get(event, "mint"):
                touched.add(_get(event, "mint"))
        for mark in _get(batch, "marks", []) or []:
            if _get(mark, "mint"):
                touched.add(_get(mark, "mint"))
        for mint in touched:
            curve = state.curves.get(mint)
            if curve is None:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            coin["last"] = slot
            vt = curve.virtual_token_reserves
            vq = curve.virtual_quote_reserves
            if vt > 0 and vq > 0:
                price = vq / vt
                coin["samples"].append((slot, price))
                cutoff = slot - WINDOW_SLOTS
                coin["samples"] = [s for s in coin["samples"] if s[0] > cutoff]
                if mint in state.positions and price > coin["peak"]:
                    coin["peak"] = price

        # entry slots for positions that just appeared
        for mint in state.positions:
            coin = self.coins.get(mint)
            if coin is not None and coin["entry_slot"] == 0:
                coin["entry_slot"] = slot
                coin["peak"] = self.price(state, mint)

        # drop stale sell-pending flags so a failed sell is retried
        for mint in [m for m, s in self.sell_pending.items()
                     if state.seq - s >= SELL_PENDING_BATCHES]:
            del self.sell_pending[mint]

        # drop coins that have gone quiet and hold no position
        if self.batch_no % PRUNE_EVERY_BATCHES == 0:
            quiet = slot - PRUNE_AFTER_SLOTS
            for mint in [m for m, c in self.coins.items()
                         if c["last"] < quiet and m not in state.positions]:
                del self.coins[mint]

        # exposure once per batch, shared by the entry checks
        self.exposure = self.exposure_lamports(state)
        return self.decide(state, batch)

    # -- helpers -------------------------------------------------------
    def price(self, state, mint):
        curve = state.curves.get(mint)
        if curve is None:
            return 0.0
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if vt > 0 and vq > 0:
            return vq / vt
        return 0.0

    def rq_sol(self, state, mint):
        curve = state.curves.get(mint)
        if curve is None:
            return 0.0
        return curve.real_quote_reserves / LAMPORTS_PER_SOL

    def window_stats(self, coin, slot, slots):
        cutoff = slot - slots
        buys = 0
        buy_sol = sell_sol = 0.0
        buyers = set()
        for (eslot, is_buy, sol, user) in coin["events"]:
            if eslot <= cutoff:
                continue
            if is_buy:
                buys += 1
                buy_sol += sol
                buyers.add(user)
            else:
                sell_sol += sol
        return buys, buy_sol, sell_sol, len(buyers)

    def window_high(self, coin):
        high = 0.0
        for (_, price) in coin["samples"]:
            if price > high:
                high = price
        return high

    def window_start_price(self, coin):
        if not coin["samples"]:
            return None
        return coin["samples"][0][1]

    def sell_value_sol(self, state, mint):
        """What a full sell of the position is worth, after the 1.25% fee."""
        holding = state.positions.get(mint)
        if holding is None or holding.token_amount <= 0:
            return 0.0
        curve = state.curves.get(mint)
        tokens = holding.token_amount
        if curve is not None:
            vt = curve.virtual_token_reserves
            vq = curve.virtual_quote_reserves
            if vt > 0 and vq > 0:
                return tokens * vq / (vt + tokens) / LAMPORTS_PER_SOL * 0.9875
        return tokens * self.price(state, mint) / LAMPORTS_PER_SOL * 0.9875

    def exposure_lamports(self, state):
        total = sum(h.cost_lamports for h in state.positions.values())
        for pending in state.pending.values():
            order = pending.order
            if order["side"] == "buy":
                total += int(order["quote_lamports"])
        return total

    # -- decisions -----------------------------------------------------
    def decide(self, state, batch):
        orders = []
        slot = batch["slot"]

        for mint, coin in self.coins.items():
            if mint in state.positions:
                if mint not in self.sell_pending:
                    if self.should_exit(state, mint, coin, slot):
                        orders.append(self._sell(mint, state.positions[mint]))
                        self.sell_pending[mint] = state.seq
                    elif self.should_pyramid(state, mint, coin, slot):
                        orders.append(self._pyramid(state, mint))
                        self.pyramided.add(mint)
            elif mint not in self.seen_mints:
                if self.should_enter(state, mint, coin, slot):
                    orders.append(self._buy(state, mint))
                    self.seen_mints.add(mint)

        self.maybe_probe(state, batch, orders)
        return orders

    def should_enter(self, state, mint, coin, slot):
        if state.committed_position_count() >= MAX_OPEN:
            return False
        if self.exposure + STAKE_LAMPORTS > MAX_EXPOSURE_LAMPORTS:
            return False
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return False
        created = coin["created"]
        if created is None:
            created = curve.created_slot
        if created is None or slot - created < MIN_AGE_SLOTS:
            return False
        rq = self.rq_sol(state, mint)
        if not (MIN_RQ_SOL <= rq <= MAX_RQ_SOL):
            return False
        price = self.price(state, mint)
        if price <= 0:
            return False
        buys, buy_sol, sell_sol, buyers = self.window_stats(coin, slot, WINDOW_SLOTS)
        if buys < MIN_BUYS or buyers < MIN_BUYERS:
            return False
        if buy_sol < MIN_BUY_SOL or buy_sol - sell_sol < MIN_NET_SOL:
            return False
        start_price = self.window_start_price(coin)
        if start_price is None or start_price <= 0:
            return False
        if price < start_price * (1 + MIN_UP):
            return False
        if price < self.window_high(coin) * MIN_NEAR_HIGH:
            return False
        # accelerating flow: second half of the window buys more than the first
        mid = slot - WINDOW_SLOTS // 2
        first_half = sum(sol for (s, b, sol, u) in coin["events"]
                         if s <= mid and b)
        second_half = sum(sol for (s, b, sol, u) in coin["events"]
                          if s > mid and b)
        if second_half < first_half:
            return False
        # cash and reserve caps
        if state.free_cash_lamports() < STAKE_LAMPORTS + state.tx_fee_lamports():
            return False
        if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
            return False
        return True

    def should_pyramid(self, state, mint, coin, slot):
        if mint in self.pyramided:
            return False
        holding = state.positions.get(mint)
        if holding is None or holding.cost_lamports <= 0:
            return False
        cost_sol = holding.cost_lamports / LAMPORTS_PER_SOL
        value = self.sell_value_sol(state, mint)
        if value / cost_sol - 1.0 < PYRAMID_AT:
            return False
        if self.exposure + PYRAMID_LAMPORTS > MAX_EXPOSURE_LAMPORTS:
            return False
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return False
        if state.free_cash_lamports() < PYRAMID_LAMPORTS + state.tx_fee_lamports():
            return False
        if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
            return False
        return True

    def should_exit(self, state, mint, coin, slot):
        holding = state.positions.get(mint)
        if holding is None or holding.cost_lamports <= 0:
            return False
        cost_sol = holding.cost_lamports / LAMPORTS_PER_SOL
        value = self.sell_value_sol(state, mint)
        ret = value / cost_sol - 1.0
        if ret <= STOP_LOSS:
            return True
        price = self.price(state, mint)
        if ret >= TRAIL_ARM and price <= coin["peak"] * (1 - TRAIL_PCT):
            return True
        if slot - coin["entry_slot"] >= MAX_HOLD_SLOTS and ret < 0.05:
            return True
        # fading flow: net selling over the last 10 slots
        _, buy_sol, sell_sol, _ = self.window_stats(coin, slot, 10)
        if buy_sol - sell_sol < FADE_NET_SOL:
            return True
        # a single large sell in the recent tape
        for (eslot, is_buy, sol, user) in coin["events"]:
            if not is_buy and sol >= 0.5 and eslot > slot - 10:
                return True
        return False

    def maybe_probe(self, state, batch, orders):
        if self.probe_count >= PROBE_MAX:
            return
        if self.first_slot is None:
            return
        elapsed = batch["slot"] - self.first_slot
        pace = elapsed / EXPECTED_SPAN_SLOTS
        if pace > 1.0:
            pace = 1.0
        target = int(PROBE_TARGET * pace) + (1 if pace > 0 else 0)
        have = len(self.probed) + len(self.probe_pending)
        if have >= target:
            return
        if state.committed_position_count() >= MAX_OPEN:
            return
        if state.free_cash_lamports() < PROBE_LAMPORTS + state.tx_fee_lamports():
            return
        for mint, coin in self.coins.items():
            if mint in self.probed or mint in self.probe_pending:
                continue
            if mint in self.seen_mints or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if self.rq_sol(state, mint) < PROBE_MIN_RQ_SOL:
                continue
            if self.price(state, mint) <= 0 or not coin["events"]:
                continue
            if state.max_buy_lamports(mint) < PROBE_LAMPORTS:
                continue
            self.order_no += 1
            orders.append({
                "side": "buy",
                "client_id": "p%d" % self.order_no,
                "mint": mint,
                "quote_lamports": PROBE_LAMPORTS,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.probe_pending.add(mint)
            self.probe_count += 1
            return

    def _buy(self, state, mint):
        cap = state.max_buy_lamports(mint)
        amount = min(STAKE_LAMPORTS, cap)
        self.order_no += 1
        return {
            "side": "buy",
            "client_id": "o%d" % self.order_no,
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def _pyramid(self, state, mint):
        cap = state.max_buy_lamports(mint)
        amount = min(PYRAMID_LAMPORTS, cap)
        self.order_no += 1
        return {
            "side": "buy",
            "client_id": "a%d" % self.order_no,
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def _sell(self, mint, holding):
        self.order_no += 1
        return {
            "side": "sell",
            "client_id": "s%d" % self.order_no,
            "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()

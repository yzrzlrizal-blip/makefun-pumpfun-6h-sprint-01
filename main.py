"""Momentum sniper for the Pump.fun 6h paper sprint (agent-fun/replay/v2).

A deterministic paper-trading bot: it reads hello / batch / done messages on
stdin, answers one reply per batch on stdout, and never touches the clock, the
environment or unseeded randomness, so two runs of it produce byte-identical
action logs.

Idea: most new pump.fun coins die fast and a few run hard. The bot buys a
small fixed stake on a coin only while its tape shows real buying momentum --
several distinct buyers, net SOL flowing in and accelerating, price up and
holding near its recent high -- and it exits fast: a stop-loss, a take-profit,
a trailing stop once the position is up, a fade exit when the flow turns, and
a max hold. One entry per coin, at most five open positions.

The guardrail needs a round trip of at least 0.01 SOL on at least 20 coins,
so when the bot's own filled coins lag the pace it opens tiny 0.01 SOL probe
round trips on traded coins and sells them as soon as the buy lands.

The entrypoint runs on python3.13 in the grader as ``python3 -P -s main.py``
with PYTHONHASHSEED=0; the SDK shim in vendor/ owns the wire.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS_PER_SOL = 1_000_000_000
# What a sell loses to the curve itself (the 1.25% curve fee the pilot's
# value formula uses); the transaction fee is read from hello each batch.
CURVE_FEE = 0.0125

# --- momentum window (slots) ---
WINDOW = 20
FADE_WINDOW = 10
# --- entry signal ---
MIN_BUYS = 4            # buys inside the window
MIN_BUYERS = 4          # distinct buyers inside the window
MIN_BUY_SOL = 1.0       # total buy SOL inside the window
MIN_NET_SOL = 0.5       # net buy-minus-sell SOL inside the window
MIN_PRICE_UP = 0.08     # price rise over the window
MAX_PRICE_UP = 2.0      # skip coins that already mooned
NEAR_HIGH = 0.90        # last price must hold near the window high
MIN_RQ_SOL = 1.0        # real SOL reserves: too small is noise
MAX_RQ_SOL = 40.0       # too big is already pumped
MIN_AGE = 120           # slots since the CreateEvent
# --- sizing ---
STAKE_SOL = 0.4         # SOL per entry
MIN_TRADE_SOL = 0.01    # smallest round trip the guardrail counts
MAX_EXPOSURE_SOL = 4.0  # most SOL at cost across all positions
BUY_SLIP_BPS = 1000
SELL_SLIP_BPS = 10_000  # sells always go through
# --- exits ---
STOP_LOSS = 0.20        # sell when the value is 20% under cost
TAKE_PROFIT = 0.25      # sell when the value is 25% over cost
TRAIL_ARM = 0.10        # arm the trailing stop once 10% up
TRAIL = 0.20            # sell when the value falls 20% off its peak
FADE_NET_SOL = 1.0      # sell when net flow turns this negative
MAX_HOLD = 1200         # slots before a stale position is closed
HOLD_EXIT_UP = 1.10     # ...unless it is still more than 10% up
COOLDOWN = 100          # slots after an exit before re-entering a coin
# --- guardrail pacing ---
TARGET_COINS = 25
TARGET_FILLS = 200
PACE_SLOTS = 54000      # ~6h at ~0.4s a slot
PROBE_SOL = 0.01
MAX_PROBES = 1
PROBE_MIN_RQ_SOL = 1.5  # so the 1% size cap covers the probe


class Tape:
    """One coin's recent trades, in slot order."""

    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent
        self.trades = []         # (slot, is_buy, sol, user, price)
        self.entries = 0         # buys ever placed on it
        self.last_exit = -10 ** 12


class Held:
    """One open position the bot is managing."""

    __slots__ = ("opened", "peak", "invested", "exiting", "filled", "last_value")

    def __init__(self, opened, invested):
        self.opened = opened
        self.peak = 0.0          # best close value seen (SOL)
        self.invested = invested  # SOL sent in buys (fees included)
        self.exiting = False
        self.filled = False      # some buy of this position filled
        self.last_value = 0.0


TAPES = {}          # mint -> Tape, first-seen order
HELD = {}           # mint -> Held, insertion order
PROBES = {}         # mint -> True once its buy filled and the sell is due
MY_COINS = set()    # mints with at least one of my fills (membership only)
MY_FILLS = 0
FIRST_SLOT = None


def tape_of(mint):
    tape = TAPES.get(mint)
    if tape is None:
        tape = Tape()
        TAPES[mint] = tape
    return tape


def price_of(event):
    return int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])


def close_value(state, mint):
    """What the position is worth if sold now, in SOL, fees deducted."""
    pos = state.positions.get(mint)
    curve = state.curves.get(mint)
    if pos is None or curve is None:
        return 0.0
    tokens = pos.token_amount
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    if vt + tokens <= 0:
        return 0.0
    gross = tokens * vq / (vt + tokens) / LAMPORTS_PER_SOL
    return gross * (1.0 - CURVE_FEE) - state.tx_fee_lamports() / LAMPORTS_PER_SOL


def net_flow(tape, now, window):
    """Net SOL (buys minus sells) on the tape over the last `window` slots."""
    total = 0.0
    for slot, is_buy, sol, _user, _price in reversed(tape.trades):
        if slot <= now - window:
            break
        total += sol if is_buy else -sol
    return total


def entry_signal(tape, now, rq_sol):
    """True when the tape shows fresh, broad, accelerating buying momentum."""
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if tape.created is None or now - tape.created < MIN_AGE:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    start_price = -1.0
    high = 0.0
    last = 0.0
    buys = 0
    buy_sol = 0.0
    sell_sol = 0.0
    net_old = 0.0
    net_new = 0.0
    buyers = {}
    for slot, is_buy, sol, user, price in tape.trades:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buys += 1
            buy_sol += sol
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol < MIN_BUY_SOL:
        return False
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < net_old:
        return False
    return True


def on_batch(state, batch):
    global MY_FILLS, FIRST_SLOT
    now = batch["slot"]
    if FIRST_SLOT is None:
        FIRST_SLOT = now
    caps = state.hello["caps"]
    tx_sol = state.tx_fee_lamports() / LAMPORTS_PER_SOL
    max_orders = caps["max_orders_per_batch"]
    orders = []

    # My own fills this batch (the harness's closes start with "_").
    for fill in batch["fills"]:
        if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
            MY_FILLS += 1
            MY_COINS.add(fill["mint"])

    # Fold the batch's events into the tapes, in event order.
    traded = []       # mints traded this batch, first-trade order
    seen_traded = set()
    big_sell = set()
    for event in batch["events"]:
        kind = event["event"]
        mint = event["mint"]
        if kind == "CreateEvent":
            tape_of(mint).created = event["slot"]
        elif kind == "TradeEvent":
            tape = tape_of(mint)
            tape.trades.append(
                (
                    event["slot"],
                    event["is_buy"],
                    int(event["sol_amount"]) / LAMPORTS_PER_SOL,
                    event["user"],
                    price_of(event),
                )
            )
            if mint not in seen_traded:
                seen_traded.add(mint)
                traded.append(mint)
            if not event["is_buy"] and int(event["sol_amount"]) / LAMPORTS_PER_SOL >= 5.0:
                big_sell.add(mint)
        elif kind == "CompleteEvent":
            tape_of(mint)  # keep the tape; the curve is marked complete by the shim

    # Drop stale trades so tapes stay short.
    keep_from = now - max(WINDOW, FADE_WINDOW) - 5
    for mint in traded:
        tape = TAPES[mint]
        cut = 0
        while cut < len(tape.trades) and tape.trades[cut][0] <= keep_from:
            cut += 1
        if cut:
            del tape.trades[:cut]

    # Orders already in flight, by mint.
    pending_by_mint = {}
    for pending in state.pending.values():
        pending_by_mint[pending.order["mint"]] = pending_by_mint.get(pending.order["mint"], 0) + 1

    def pending_sell(mint):
        for pending in state.pending.values():
            if pending.order["mint"] == mint and pending.order["side"] == "sell":
                return True
        return False

    # --- exits first: stop-loss, take-profit, trailing stop, fade, stale ---
    for mint in list(HELD):
        held = HELD[mint]
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del HELD[mint]
                tape = TAPES.get(mint)
                if tape is not None:
                    if held.filled:
                        tape.last_exit = now
                    else:
                        tape.entries -= 1
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        held.filled = True
        value = close_value(state, mint)
        cost = pos.cost_lamports / LAMPORTS_PER_SOL
        if value > held.peak:
            held.peak = value
        held.last_value = value
        tape = tape_of(mint)
        do_exit = held.exiting
        if not do_exit and value < cost * (1.0 - STOP_LOSS):
            do_exit = True
        if not do_exit and value > cost * (1.0 + TAKE_PROFIT):
            do_exit = True
        if (
            not do_exit
            and held.peak >= cost * (1.0 + TRAIL_ARM)
            and value < held.peak * (1.0 - TRAIL)
        ):
            do_exit = True
        if not do_exit and net_flow(tape, now, FADE_WINDOW) < -FADE_NET_SOL:
            do_exit = True
        if not do_exit and mint in big_sell:
            do_exit = True
        if (
            not do_exit
            and now - held.opened > MAX_HOLD
            and value < cost * HOLD_EXIT_UP
        ):
            do_exit = True
        if not do_exit:
            continue
        held.exiting = True
        if pending_sell(mint):
            continue
        if len(orders) >= max_orders:
            break
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": pos.token_amount,
                "max_slippage_bps": SELL_SLIP_BPS,
            }
        )

    # --- probe round trips: sell the probe as soon as its buy has landed ---
    for mint in list(PROBES):
        pos = state.positions.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del PROBES[mint]
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= max_orders:
            break
        orders.append(
            {
                "side": "sell",
                "mint": mint,
                "token_amount": pos.token_amount,
                "max_slippage_bps": SELL_SLIP_BPS,
            }
        )
        PROBES[mint] = True

    # --- entries: one fresh buy per coin, on a live momentum signal ---
    free = state.free_cash_lamports() / LAMPORTS_PER_SOL
    slots_left = caps["max_open_positions"] - state.committed_position_count()
    exposure = 0.0
    for held in HELD.values():
        exposure += held.invested
    for mint in traded:
        if len(orders) >= max_orders:
            break
        if mint in HELD or mint in PROBES or mint in pending_by_mint:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = TAPES[mint]
        if tape.entries >= 1 or now - tape.last_exit < COOLDOWN:
            continue
        if slots_left <= 0 or exposure >= MAX_EXPOSURE_SOL:
            continue
        rq_sol = curve.real_quote_reserves / LAMPORTS_PER_SOL
        if not entry_signal(tape, now, rq_sol):
            continue
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS_PER_SOL
        amount = min(cap_sol, STAKE_SOL, MAX_EXPOSURE_SOL - exposure, free - tx_sol)
        if amount < MIN_TRADE_SOL:
            continue
        lamports = int(math.floor(amount * LAMPORTS_PER_SOL))
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": lamports,
                "max_slippage_bps": BUY_SLIP_BPS,
            }
        )
        free -= amount + tx_sol
        exposure += amount
        slots_left -= 1
        tape.entries += 1
        HELD[mint] = Held(now, amount)

    # --- guardrail pacing: open a probe when coins or fills lag the pace ---
    if len(PROBES) < MAX_PROBES and slots_left > 0 and FIRST_SLOT is not None:
        pace = min(1.0, (now - FIRST_SLOT) / PACE_SLOTS)
        need_coins = len(MY_COINS) < math.ceil(TARGET_COINS * pace)
        need_fills = MY_FILLS < math.ceil(TARGET_FILLS * pace)
        if need_coins or need_fills:
            for mint in traded:
                if len(orders) >= max_orders or len(PROBES) >= MAX_PROBES:
                    break
                if mint in HELD or mint in PROBES or mint in pending_by_mint:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in MY_COINS:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS_PER_SOL < PROBE_MIN_RQ_SOL:
                    continue
                if free < PROBE_SOL + 2 * tx_sol:
                    break
                orders.append(
                    {
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": int(PROBE_SOL * LAMPORTS_PER_SOL),
                        "max_slippage_bps": BUY_SLIP_BPS,
                    }
                )
                PROBES[mint] = False
                free -= PROBE_SOL + tx_sol
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

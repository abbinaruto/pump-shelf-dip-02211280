#!/usr/bin/env python3
"""Shelf-dip reversion bot for pumpfun-replay/v2 (paper only).

Thesis: chasing the first vertical pays the top; the repeatable edge in a
6h replay is the established curve that already proved demand (real SOL
in, many distinct buyers), pulled back 15-45% from its peak to a shelf,
and shows buy flow returning. We buy that dip while price is still well
above its first print, take profits sooner than a momentum bot, and cut
quickly if the shelf breaks. A pace filler keeps the 20-coin round-trip
guardrail reachable in a quiet window.
Deterministic: no clock, no randomness, sorted candidate order.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MIN_REAL = int(4 * SOL)        # proven demand, cap allows a real ticket
MAX_REAL = int(45 * SOL)       # stay clear of graduation churn
MIN_TRADES = 25
MIN_BUYERS = 10
DIP_MIN = 0.55                 # price vs peak: at most 45% below peak
DIP_MAX = 0.85                 # and at least 15% below it (a real dip)
MIN_MULT = 1.3                 # still well above first seen price
MAX_MULT = 6.0
MAX_AGE = 45000                # slots since create
BASE_TICKET = 0.06             # SOL at score 1.0
MAX_TICKET = 0.12
FILLER_TICKET = 0.025
TARGET_TRIPS = 28
FILLER_AFTER = 9000
BANK_HALF_AT = 1.22            # +22%: sell half
HARD_TAKE_AT = 1.45            # +45%: sell everything
TRAIL_ARM = 1.18
TRAIL_GAP = 0.91               # exit 9% below peak once armed
STOP_AT = 0.88                 # -12%: shelf broke, cut
STALE_SLOTS = 5000             # ~33 min without progress: leave
COOLDOWN = 3000
MAX_ENTRIES_PER_MINT = 2
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 3000


class Coin:
    __slots__ = ("first_price", "peak_price", "created_slot", "trades",
                 "buyers", "buy_flow", "sell_flow", "flow_slot", "entries",
                 "cooldown_until", "complete")

    def __init__(self, slot):
        self.first_price = 0.0
        self.peak_price = 0.0
        self.created_slot = slot
        self.trades = 0
        self.buyers = set()
        self.buy_flow = 0.0
        self.sell_flow = 0.0
        self.flow_slot = slot
        self.entries = 0
        self.cooldown_until = -1
        self.complete = False


class Held:
    __slots__ = ("entry_price", "peak_price", "since_slot", "banked")

    def __init__(self, price, slot):
        self.entry_price = price
        self.peak_price = price
        self.since_slot = slot
        self.banked = False


coins = {}
held = {}
pending_buy = {}
pending_sell = set()
completed_trips = set()
first_slot = -1


def price_of(curve):
    if curve is None or curve.virtual_token_reserves == 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def decay(coin, slot):
    gap = slot - coin.flow_slot
    if gap > 0:
        factor = 0.5 ** (gap / 600.0)  # ~4 min half-life
        coin.buy_flow *= factor
        coin.sell_flow *= factor
        coin.flow_slot = slot


def observe(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(e.get("slot", slot))
            coins[mint] = coin
        price = price_of(state.curves.get(mint))
        if price > 0:
            if coin.first_price == 0.0:
                coin.first_price = price
            coin.peak_price = max(coin.peak_price, price)
        if e["event"] == "TradeEvent":
            coin.trades += 1
            decay(coin, slot)
            amount = int(e.get("sol_amount", 0)) / SOL
            if e.get("is_buy"):
                coin.buy_flow += amount
                if e.get("user"):
                    coin.buyers.add(e["user"])
            else:
                coin.sell_flow += amount
        elif e["event"] == "CompleteEvent":
            coin.complete = True
    for mint in list(held):
        if mint not in state.positions:
            completed_trips.add(mint)
            del held[mint]
    for mint, price in list(pending_buy.items()):
        if mint in state.positions:
            held[mint] = Held(price, slot)
            del pending_buy[mint]
        elif not any(p.order.get("mint") == mint and p.order["side"] == "buy"
                     for p in state.pending.values()):
            del pending_buy[mint]
    for mint in list(pending_sell):
        if not any(p.order.get("mint") == mint and p.order["side"] == "sell"
                   for p in state.pending.values()):
            pending_sell.discard(mint)


def exit_orders(state, slot, budget):
    orders = []
    for mint in sorted(held):
        if len(orders) >= budget or mint in pending_sell:
            continue
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or curve.complete:
            continue
        h = held[mint]
        price = price_of(curve)
        if price <= 0 or h.entry_price <= 0:
            continue
        h.peak_price = max(h.peak_price, price)
        mult = price / h.entry_price
        coin = coins.get(mint)
        if coin is not None:
            decay(coin, slot)
        flow_dead = (coin is not None and coin.sell_flow > 2.5 * coin.buy_flow + 0.2
                     and mult < 1.05)
        sell_frac = 0.0
        if mult >= HARD_TAKE_AT or mult <= STOP_AT or flow_dead:
            sell_frac = 1.0
        elif h.peak_price / h.entry_price >= TRAIL_ARM and price <= h.peak_price * TRAIL_GAP:
            sell_frac = 1.0
        elif slot - h.since_slot >= STALE_SLOTS and mult < 1.04:
            sell_frac = 1.0
        elif mult >= BANK_HALF_AT and not h.banked:
            sell_frac = 0.5
            h.banked = True
        if sell_frac > 0:
            amount = int(pos.token_amount * sell_frac)
            if amount > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pending_sell.add(mint)
                if sell_frac == 1.0 and coin is not None:
                    coin.cooldown_until = slot + COOLDOWN
    return orders


def score_coin(coin, curve, slot):
    if coin.complete or curve is None or curve.complete:
        return None
    real = curve.real_quote_reserves
    if slot - coin.created_slot > MAX_AGE or slot < coin.cooldown_until:
        return None
    if coin.entries >= MAX_ENTRIES_PER_MINT or coin.first_price <= 0 or coin.peak_price <= 0:
        return None
    price = price_of(curve)
    if price <= 0:
        return None
    mult = price / coin.first_price
    dip = price / coin.peak_price
    decay(coin, slot)
    flow_back = coin.buy_flow >= 1.3 * coin.sell_flow + 0.1
    strong = (MIN_REAL <= real <= MAX_REAL and coin.trades >= MIN_TRADES
              and len(coin.buyers) >= MIN_BUYERS and DIP_MIN <= dip <= DIP_MAX
              and MIN_MULT <= mult <= MAX_MULT and flow_back)
    if strong:
        # deeper dip (within band) and broader buyer base score higher
        score = 0.8 + 0.4 * (DIP_MAX - dip) / (DIP_MAX - DIP_MIN)
        score += 0.2 * min(len(coin.buyers), 40) / 40.0
        return score, False
    if real >= int(1.5 * SOL) and coin.trades >= 5 and mult <= 2.5 \
            and coin.buy_flow >= coin.sell_flow:
        return 0.5, True
    return None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot < 0:
        first_slot = slot
    observe(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)
    elapsed = slot - first_slot
    trips_done = len(completed_trips) + len(held) + len(pending_buy)
    behind = elapsed >= FILLER_AFTER and trips_done < TARGET_TRIPS * elapsed / 48000.0
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0 or len(orders) >= budget:
        return orders
    candidates = []
    for mint, coin in coins.items():
        if mint in held or mint in pending_buy:
            continue
        scored = score_coin(coin, state.curves.get(mint), slot)
        if scored is None:
            continue
        score, is_filler = scored
        if is_filler and not behind:
            continue
        candidates.append((-score, mint, is_filler))
    candidates.sort()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for neg_score, mint, is_filler in candidates:
        if slots_free <= 0 or len(orders) >= budget:
            break
        if is_filler and slots_free <= 1 and not behind:
            continue
        cap = state.max_buy_lamports(mint)
        ticket_sol = FILLER_TICKET if is_filler else min(
            MAX_TICKET, BASE_TICKET * (-neg_score))
        amount = min(cap, int(ticket_sol * SOL))
        if amount < int(0.021 * SOL) or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pending_buy[mint] = price_of(state.curves.get(mint))
        coins[mint].entries += 1
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

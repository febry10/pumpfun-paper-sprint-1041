"""Ramp-and-ride paper trader for the pump.fun replay harness (agent-fun/replay/v2).

Idea: most fresh pump.fun coins die immediately; a minority attract a broad
retail crowd whose buying ramps the real SOL reserve up quickly while the coin
is still young. This bot waits for that signature -- young coin, reserve
ramping over the last minute or so of slots, many distinct buyers, no single
wallet dominating, sells still a small share of flow -- then buys a modest
stake (bounded by the harness order cap), adds only while the position is in
profit and the reserve is still climbing, lets winners run behind a trailing
exit, and leaves on a stop-loss, a reserve collapse, or a hard hold limit.
A pacing layer (below) adds tiny filler rides when the coin count lags the
pace the final guardrail needs.

The bot is deterministic: it reads only the hello/batch stream (slot numbers,
events, marks, fills, account) and keeps all state in memory. No clock, no
randomness, no network, standard library only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry selection -------------------------------------------------------
MIN_AGE_SLOTS = 4            # let the first prints land before judging a coin
MAX_AGE_SLOTS = 140          # only young coins; older ones are a different game
MIN_REAL_SOL = 8.0           # reserve must already show real money
MAX_REAL_SOL = 45.0          # past this the easy part of the curve is gone
RAMP_WINDOW_SLOTS = 70       # look-back for the reserve ramp
MIN_RAMP_RATIO = 1.45        # real reserve up at least 45% over the window
MIN_BUYERS = 18              # distinct buying wallets so far
MIN_BUYS = 24                # buy prints so far
MAX_SELL_SHARE = 0.22        # sell SOL / buy SOL ceiling
MAX_WHALE_SHARE = 0.30       # biggest single buyer / total buy SOL ceiling
MIN_TRADE_SOL = 0.03         # the triggering buy should be a real retail print
MAX_TRADE_SOL = 4.0          # ... but not one whale shoving the curve
STAKE_SOL = 0.35             # first stake target (order cap may cut it)
MIN_STAKE_SOL = 0.05         # below this the round trip is not worth the fees

# --- position management ---------------------------------------------------
TAKE_PROFIT = 4.00           # winners run far; only bank a 4x outright
STOP_LOSS = 0.85             # sell everything at -15% versus cost
TRAIL_ARM = 1.80             # trailing exit arms once up 80%
TRAIL_GIVEBACK = 0.75        # ... and fires on a fall to 75% of the peak ratio
MAX_HOLD_SLOTS = 300         # hard time stop
STALE_SLOTS = 130            # flat for this long -> leave
STALE_RATIO = 1.03
RESERVE_DROP = 0.68          # reserve down to 68% of its post-entry peak -> leave
ADD_MIN_RATIO = 1.18         # adds only in clear profit ...
ADD_GAP_SLOTS = 25           # ... spaced out ...
MAX_ADDS = 2                 # ... and at most twice
ADD_STAKE_SOL = 0.20
MAX_POSITION_COST_SOL = 0.85
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 3000
CASH_FLOOR_SOL = 1.0         # never spend the last SOL of the 10 SOL roll

# --- guardrail pacing ------------------------------------------------------
# The final ranks only bots with a >=0.01 SOL round trip on >=20 coins ahead
# of the rest, over a six-hour window. The strict signal alone may not reach
# 20 coins in six hours, so the bot paces itself against the block clock in
# the event stream: if entries fall behind ~4.5 coins/hour, it takes small
# "filler" rides on a looser version of the same signature -- tiny stake,
# quick exit, no adds, and only while at least two position slots stay free
# for strict-signal coins. Fillers cost little when wrong and keep the
# round-trip count safely over the bar.
PACE_COINS_PER_HOUR = 5.0
FILLER_STAKE_SOL = 0.025
FILLER_MIN_BUYERS = 10
FILLER_MIN_BUYS = 12
FILLER_MIN_RAMP = 1.25
FILLER_MIN_REAL_SOL = 5.0
FILLER_MAX_REAL_SOL = 60.0
FILLER_MAX_SELL_SHARE = 0.32
FILLER_MAX_WHALE_SHARE = 0.38
FILLER_MAX_AGE_SLOTS = 200
FILLER_TAKE_PROFIT = 1.40
FILLER_STOP_LOSS = 0.90
FILLER_MAX_HOLD_SLOTS = 80


class Coin:
    """Per-mint flow bookkeeping gathered from TradeEvents."""

    __slots__ = (
        "created_slot", "buyers", "buyer_sol", "buys", "sells",
        "buy_sol", "sell_sol", "snaps", "peak_real", "last_trade_slot",
    )

    def __init__(self, slot):
        self.created_slot = slot
        self.buyers = set()
        self.buyer_sol = {}
        self.buys = 0
        self.sells = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.snaps = []          # (slot, real_quote_reserves) recent prints
        self.peak_real = 0
        self.last_trade_slot = slot


class Position:
    """Our own notes on a held mint (the account itself lives in state)."""

    __slots__ = ("entry_slot", "peak_ratio", "peak_real", "adds", "last_add_slot", "filler")

    def __init__(self, slot, real, filler=False):
        self.entry_slot = slot
        self.peak_ratio = 1.0
        self.peak_real = real
        self.adds = 0
        self.last_add_slot = slot
        self.filler = filler


coins = {}
positions = {}       # mint -> Position, for mints we bought (or are buying)
entered = set()      # every mint ever bought: one ride per coin, no re-entry churn
selling = set()      # mints with a sell already sent and not yet reported
clock = {"first": None, "now": None}   # block_time span seen in the stream


def _sol(lamports):
    return lamports / SOL


def _mark_ratio(state, mint):
    """Estimated sell proceeds (after ~1.25% curve fees) over cost, or None.

    Selling t tokens into a constant-product curve returns roughly
    v_quote * t / (v_token + t); the harness then takes its percentage fees.
    """
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or holding.cost_lamports <= 0:
        return None
    if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
        return None
    t = holding.token_amount
    gross = curve.virtual_quote_reserves * t / (curve.virtual_token_reserves + t)
    return gross * 0.9875 / holding.cost_lamports


def _ramp_ratio(coin, slot, real_now):
    """Real reserve now versus the oldest snapshot inside the ramp window."""
    cutoff = slot - RAMP_WINDOW_SLOTS
    base = None
    for snap_slot, snap_real in coin.snaps:
        if snap_slot >= cutoff:
            base = snap_real
            break
    if base is None or base <= 0:
        return None
    return real_now / base


def _entry_signal(state, mint, coin, event, slot, filler=False):
    """True when a young coin shows the broad-retail reserve ramp we ride.

    With filler=True the same signature is judged by the looser pacing
    thresholds instead of the strict ones.
    """
    if filler:
        max_age, min_real, max_real = FILLER_MAX_AGE_SLOTS, FILLER_MIN_REAL_SOL, FILLER_MAX_REAL_SOL
        min_ramp, min_buyers, min_buys = FILLER_MIN_RAMP, FILLER_MIN_BUYERS, FILLER_MIN_BUYS
        max_sell, max_whale = FILLER_MAX_SELL_SHARE, FILLER_MAX_WHALE_SHARE
    else:
        max_age, min_real, max_real = MAX_AGE_SLOTS, MIN_REAL_SOL, MAX_REAL_SOL
        min_ramp, min_buyers, min_buys = MIN_RAMP_RATIO, MIN_BUYERS, MIN_BUYS
        max_sell, max_whale = MAX_SELL_SHARE, MAX_WHALE_SHARE
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    age = slot - coin.created_slot
    if age < MIN_AGE_SLOTS or age > max_age:
        return False
    real = _sol(curve.real_quote_reserves)
    if real < min_real or real > max_real:
        return False
    trade_sol = _sol(int(event["sol_amount"]))
    if trade_sol < MIN_TRADE_SOL or trade_sol > MAX_TRADE_SOL:
        return False
    if len(coin.buyers) < min_buyers or coin.buys < min_buys:
        return False
    if coin.buy_sol <= 0 or coin.sell_sol > max_sell * coin.buy_sol:
        return False
    biggest = max(coin.buyer_sol.values()) if coin.buyer_sol else 0
    if biggest > max_whale * coin.buy_sol:
        return False
    ramp = _ramp_ratio(coin, slot, curve.real_quote_reserves)
    if ramp is None or ramp < min_ramp:
        return False
    return True


def _behind_pace():
    """True when entered coins lag the guardrail pace for the elapsed window."""
    if clock["first"] is None or clock["now"] is None:
        return False
    elapsed_hours = (clock["now"] - clock["first"]) / 3600.0
    return len(entered) < PACE_COINS_PER_HOUR * elapsed_hours


def _track_event(event, slot):
    """Fold one event into the per-coin flow book; return the Coin or None."""
    mint = event["mint"]
    kind = event["event"]
    if kind == "CreateEvent":
        if mint not in coins:
            coins[mint] = Coin(slot)
        return coins[mint]
    if kind != "TradeEvent":
        return coins.get(mint)
    coin = coins.get(mint)
    if coin is None:
        coin = coins[mint] = Coin(slot)
    amount = int(event["sol_amount"])
    if event["is_buy"]:
        coin.buys += 1
        coin.buy_sol += amount
        coin.buyers.add(event["user"])
        coin.buyer_sol[event["user"]] = coin.buyer_sol.get(event["user"], 0) + amount
    else:
        coin.sells += 1
        coin.sell_sol += amount
    real = int(event["real_quote_reserves"])
    coin.last_trade_slot = slot
    if real > coin.peak_real:
        coin.peak_real = real
    coin.snaps.append((slot, real))
    # Keep only the ramp window plus a little slack; snapshots stay small.
    cutoff = slot - RAMP_WINDOW_SLOTS - 20
    while coin.snaps and coin.snaps[0][0] < cutoff:
        coin.snaps.pop(0)
    return coin


def _prune(slot):
    """Forget coins too old to enter and not held, so memory stays bounded."""
    if slot % 64 != 0:
        return
    dead = [
        mint for mint, coin in coins.items()
        if mint not in positions and slot - coin.created_slot > MAX_AGE_SLOTS + 400
    ]
    for mint in dead:
        del coins[mint]


def _exit_orders(state, slot, budget):
    """Sells (and profitable adds) for held positions; mutates budget list."""
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in list(positions):
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None:
            # Buy still in flight or already closed by the harness: if nothing
            # is pending and we hold nothing, the ride is over.
            if mint not in pending_mints and slot - positions[mint].entry_slot > 8:
                del positions[mint]
                selling.discard(mint)
            continue
        if curve is not None and curve.complete:
            continue  # harness closes completed curves itself
        if mint in pending_mints:
            continue  # an order for this mint is already in flight
        pos = positions[mint]
        ratio = _mark_ratio(state, mint)
        if ratio is None:
            continue
        if ratio > pos.peak_ratio:
            pos.peak_ratio = ratio
        real = curve.real_quote_reserves if curve is not None else 0
        if real > pos.peak_real:
            pos.peak_real = real
        held = slot - pos.entry_slot
        reserve_collapsed = pos.peak_real > 0 and real < RESERVE_DROP * pos.peak_real
        if pos.filler:
            should_exit = (
                ratio >= FILLER_TAKE_PROFIT
                or ratio <= FILLER_STOP_LOSS
                or held >= FILLER_MAX_HOLD_SLOTS
                or reserve_collapsed
            )
        else:
            should_exit = (
                ratio >= TAKE_PROFIT
                or ratio <= STOP_LOSS
                or (pos.peak_ratio >= TRAIL_ARM and ratio <= TRAIL_GIVEBACK * pos.peak_ratio)
                or held >= MAX_HOLD_SLOTS
                or (held >= STALE_SLOTS and ratio < STALE_RATIO)
                or reserve_collapsed
            )
        if should_exit:
            if len(orders) < budget[0]:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                selling.add(mint)
            continue
        # Add only to a winner whose reserve is still climbing (never a filler).
        if pos.filler:
            continue
        coin = coins.get(mint)
        ramp = _ramp_ratio(coin, slot, real) if coin is not None else None
        if (
            ratio >= ADD_MIN_RATIO
            and pos.adds < MAX_ADDS
            and slot - pos.last_add_slot >= ADD_GAP_SLOTS
            and ramp is not None and ramp >= 1.10
            and _sol(holding.cost_lamports) < MAX_POSITION_COST_SOL
            and len(orders) < budget[0]
        ):
            cap = state.max_buy_lamports(mint)
            amount = min(cap, int(ADD_STAKE_SOL * SOL))
            free = state.free_cash_lamports() - int(CASH_FLOOR_SOL * SOL)
            if amount >= int(MIN_STAKE_SOL * SOL) and free >= amount + state.tx_fee_lamports():
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                pos.adds += 1
                pos.last_add_slot = slot
    return orders


def on_batch(state, batch):
    slot = batch["slot"]
    caps = state.hello["caps"]
    # Fills reported this batch clear our in-flight sell notes.
    for fill in batch["fills"]:
        selling.discard(fill["mint"])
    _prune(slot)

    orders = []
    budget = [caps["max_orders_per_batch"]]
    orders.extend(_exit_orders(state, slot, budget))
    budget[0] -= len(orders)

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    tx = state.tx_fee_lamports()
    spent = 0
    for event in batch["events"]:
        block_time = event.get("block_time")
        if isinstance(block_time, int):
            if clock["first"] is None:
                clock["first"] = block_time
            if clock["now"] is None or block_time > clock["now"]:
                clock["now"] = block_time
        coin = _track_event(event, slot)
        if event["event"] != "TradeEvent" or not event["is_buy"]:
            continue
        mint = event["mint"]
        if mint in entered or mint in positions or coin is None:
            continue
        if slots_free <= 0 or budget[0] <= 0:
            continue
        filler = False
        if not _entry_signal(state, mint, coin, event, slot):
            # Behind the guardrail pace, a looser signal earns a tiny ride --
            # but only while two slots stay free for strict-signal coins.
            if slots_free < 3 or not _behind_pace():
                continue
            if not _entry_signal(state, mint, coin, event, slot, filler=True):
                continue
            filler = True
        cap = state.max_buy_lamports(mint)
        stake = FILLER_STAKE_SOL if filler else STAKE_SOL
        amount = min(cap, int(stake * SOL))
        min_stake = 0.015 if filler else MIN_STAKE_SOL
        if amount < int(min_stake * SOL):
            continue
        free = state.free_cash_lamports() - spent - int(CASH_FLOOR_SOL * SOL)
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        entered.add(mint)
        curve = state.curves.get(mint)
        positions[mint] = Position(slot, curve.real_quote_reserves if curve else 0, filler)
        spent += amount + tx
        slots_free -= 1
        budget[0] -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

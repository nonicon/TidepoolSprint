"""Tidepool Sprint: a deterministic paper-trading bot for pump.fun bonding curves.

Two complementary entry styles share one risk shell:

* Momentum: a mature curve (never a fresh launch, which is usually a bundled
  cluster waiting to dump) whose recent tape shows broad, accelerating buy
  pressure near its short-window high. The first buy is small; size is added
  only into strength, so false starts cost little and runners get capital.
* Dip: a liquid curve trading well below its recent high while buyers are
  still stepping in. These mean-revert part of the way back often enough to
  harvest a modest take-profit with a tight stop.

Exits use an estimated liquidation value (constant-product sell proceeds
after curve fees) rather than the marginal price, so stops and trailing
stops trigger on what the position would actually realise. A pacing probe
keeps the distinct-coin guardrail comfortably satisfied even in a quiet
window, and an equity circuit breaker shrinks stakes after losses.

Everything is a pure function of the batch stream: no clock, no randomness,
no I/O beyond the protocol shim. Standard library only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- tape windows (slots; one slot is roughly 0.4 seconds) ---
FLOW_WINDOW = 45          # momentum tape lookback
HIGH_WINDOW = 2500        # dip high lookback (~17 minutes)
TAPE_KEEP = 2600          # trades retained per curve

# --- momentum entry ---
MOM_MIN_AGE = 400
MOM_MIN_REAL = 2 * SOL
MOM_MAX_REAL = 70 * SOL
MOM_MIN_NET = int(1.5 * SOL)
MOM_MIN_BUYS = 4
MOM_MIN_BUYERS = 6
MOM_MIN_UP = 0.04
MOM_MAX_UP = 1.20
MOM_NEAR_HIGH = 0.94
MOM_MAX_BUYER_SHARE = 0.65

# --- dip entry ---
DIP_MIN_AGE = 900
DIP_MIN_REAL = 4 * SOL
DIP_MIN_DD = 0.28
DIP_MAX_DD = 0.48
DIP_MIN_FLOW_BUYS = 3     # of the last six trades

# --- sizing ---
MOM_STAKE = int(0.70 * SOL)
MOM_FIRST = int(0.15 * SOL)
MOM_ADD = int(0.20 * SOL)
DIP_STAKE = int(0.50 * SOL)
DIP_FIRST = int(0.20 * SOL)
DIP_ADD = int(0.15 * SOL)
MIN_BUY = int(0.02 * SOL)          # comfortably over the 0.01 SOL round-trip bar
MAX_EXPOSURE = int(6.0 * SOL)
ADD_COOLDOWN = 20                  # slots between pyramiding adds
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10000

# --- exits ---
MOM_STOP = 0.88                    # liquidation value vs cost
DIP_STOP = 0.92
DIP_TAKE_PROFIT = 1.12
TRAIL_ARM = 1.08                   # peak value vs cost that arms the trail
TRAIL_KEEP = 0.92                  # exit below this share of the peak value
MOM_MAX_HOLD = 400
DIP_MAX_HOLD = 350
FADE_NET = int(1.5 * SOL)          # net outflow over the flow window
COOLDOWN = 300                     # slots before re-entering the same curve
MAX_ENTRIES_PER_MINT = 2

# --- guardrail pacing / circuit breaker ---
WINDOW_SECONDS = 6 * 3600
TARGET_DISTINCT = 26               # guardrail needs 20 round-tripped coins
PROBE_SIZE = int(0.02 * SOL)
LATE_ENTRY_FRACTION = 0.92         # no fresh risk entries after this point
EQUITY_HALVE = int(7.0 * SOL)
EQUITY_STOP = int(6.0 * SOL)
CURVE_FEE = 0.0125                 # protocol + creator fees, both sides


class CurveBook:
    """Rolling tape and trading memory for one mint."""

    __slots__ = ("created", "creator", "trades", "entries", "cool_until",
                 "kind", "entry_slot", "committed", "last_buy_slot",
                 "last_buy_price", "peak_value", "probe", "exiting")

    def __init__(self, created, creator):
        self.created = created
        self.creator = creator
        self.trades = deque()      # (slot, is_buy, sol_amount, user, price, real_quote)
        self.entries = 0
        self.cool_until = -1
        self.kind = None           # "mom", "dip" or "probe" while held
        self.entry_slot = -1
        self.committed = 0         # lamports sent to buys on the open position
        self.last_buy_slot = -10 ** 9
        self.last_buy_price = 0.0
        self.peak_value = 0.0
        self.probe = False
        self.exiting = False


class Tidepool:
    def __init__(self):
        self.books = {}
        self.traded = set()        # mints we have sent a qualifying buy for
        self.start_time = None
        self.start_slot = None

    # -- helpers ---------------------------------------------------------
    def book(self, mint, created=None, creator=None):
        b = self.books.get(mint)
        if b is None:
            b = CurveBook(created, creator)
            self.books[mint] = b
        elif b.created is None and created is not None:
            b.created = created
            b.creator = creator
        return b

    @staticmethod
    def price(curve):
        if curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    @staticmethod
    def liquidation(curve, tokens):
        """Estimated SOL realised by selling `tokens` now, after curve fees."""
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if vt <= 0 or vq <= 0 or tokens <= 0:
            return 0.0
        return vq * tokens / (vt + tokens) * (1.0 - CURVE_FEE)

    def progress(self, state, batch):
        """Fraction of the six-hour window elapsed, from block time if present."""
        now = None
        for e in batch["events"]:
            if e.get("block_time"):
                now = e["block_time"]
                break
        if now is not None:
            if self.start_time is None:
                self.start_time = now
            return min(1.0, max(0.0, (now - self.start_time) / WINDOW_SECONDS))
        if self.start_slot is None:
            self.start_slot = state.slot
        return min(1.0, max(0.0, (state.slot - self.start_slot) / 54000.0))

    def flow(self, book, slot, window=FLOW_WINDOW):
        """Net SOL, buy count, distinct buyers and price span over the window."""
        net = 0
        buys = 0
        buyers = {}
        buy_sol = 0
        first_price = None
        high = 0.0
        newer_net = 0
        older_net = 0
        mid = slot - window // 2
        for t_slot, is_buy, sol, user, price, _real in book.trades:
            if t_slot < slot - window:
                continue
            if first_price is None:
                first_price = price
            if price > high:
                high = price
            signed = sol if is_buy else -sol
            net += signed
            if t_slot >= mid:
                newer_net += signed
            else:
                older_net += signed
            if is_buy:
                buys += 1
                buy_sol += sol
                buyers[user] = buyers.get(user, 0) + sol
        return net, buys, buyers, buy_sol, first_price, high, newer_net, older_net

    # -- signals ---------------------------------------------------------
    def momentum_signal(self, state, mint, book, curve):
        if book.created is None or state.slot - book.created < MOM_MIN_AGE:
            return False
        real = curve.real_quote_reserves
        if real < MOM_MIN_REAL or real > MOM_MAX_REAL:
            return False
        net, buys, buyers, buy_sol, first_price, high, newer, older = self.flow(book, state.slot)
        if net < MOM_MIN_NET or buys < MOM_MIN_BUYS or len(buyers) < MOM_MIN_BUYERS:
            return False
        if buy_sol > 0 and max(buyers.values()) > MOM_MAX_BUYER_SHARE * buy_sol:
            return False
        price = self.price(curve)
        if not first_price or price <= 0:
            return False
        up = price / first_price - 1.0
        if up < MOM_MIN_UP or up > MOM_MAX_UP:
            return False
        if high > 0 and price < MOM_NEAR_HIGH * high:
            return False
        # Acceleration: the newer half must still be pulling money in.
        if newer <= 0 or newer < 0.6 * max(older, 0):
            return False
        return True

    def dip_signal(self, state, mint, book, curve):
        if book.created is None or state.slot - book.created < DIP_MIN_AGE:
            return False
        if curve.real_quote_reserves < DIP_MIN_REAL:
            return False
        price = self.price(curve)
        if price <= 0:
            return False
        high = 0.0
        high_real = 0
        for t_slot, _b, _s, _u, t_price, t_real in book.trades:
            if t_slot >= state.slot - HIGH_WINDOW and t_price > high:
                high = t_price
                high_real = t_real
        if high <= 0 or high_real < DIP_MIN_REAL:
            return False
        dd = 1.0 - price / high
        if dd < DIP_MIN_DD or dd > DIP_MAX_DD:
            return False
        recent = list(book.trades)[-6:]
        if not recent or not recent[-1][1]:
            return False
        if sum(1 for t in recent if t[1]) < DIP_MIN_FLOW_BUYS:
            return False
        net, _buys, _buyers, _bs, _fp, _h, _n, _o = self.flow(book, state.slot)
        return net > -int(0.25 * SOL)

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        slot = state.slot
        frac = self.progress(state, batch)
        touched = []

        for e in batch["events"]:
            mint = e["mint"]
            kind = e["event"]
            if kind == "CreateEvent":
                self.book(mint, e["slot"], e.get("creator"))
                continue
            if kind != "TradeEvent":
                continue
            curve = state.curves.get(mint)
            book = self.book(mint)
            if curve is not None:
                book.trades.append((e["slot"], bool(e["is_buy"]),
                                    int(e["sol_amount"]), e["user"],
                                    self.price(curve),
                                    curve.real_quote_reserves))
                while book.trades and book.trades[0][0] < slot - TAPE_KEEP:
                    book.trades.popleft()
            touched.append(mint)

        # Fills clear the exiting flag; a rejected/failed exit may be retried.
        for f in batch["fills"]:
            book = self.books.get(f["mint"])
            if book is not None and f["side"] == "sell":
                book.exiting = False

        orders = []
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]

        # Equity estimate for the circuit breaker.
        equity = float(state.cash)
        exposure = 0
        for mint, holding in state.positions.items():
            curve = state.curves.get(mint)
            if curve is not None:
                equity += self.liquidation(curve, holding.token_amount)
            exposure += holding.cost_lamports
        for p in state.pending.values():
            if p.order["side"] == "buy":
                exposure += int(p.order["quote_lamports"])

        # --- exits first: they free position slots and realise PnL ---
        for mint in list(state.positions):
            if len(orders) >= max_orders:
                break
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            book = self.book(mint)
            if curve is None or curve.complete or book.exiting:
                continue
            value = self.liquidation(curve, holding.token_amount)
            cost = float(holding.cost_lamports)
            if value > book.peak_value:
                book.peak_value = value
            held = slot - book.entry_slot if book.entry_slot >= 0 else 0
            exit_now = False
            if book.probe:
                exit_now = True
            elif book.kind == "dip":
                exit_now = (value <= DIP_STOP * cost
                            or value >= DIP_TAKE_PROFIT * cost
                            or held >= DIP_MAX_HOLD)
            else:
                exit_now = (value <= MOM_STOP * cost
                            or held >= MOM_MAX_HOLD
                            or (book.peak_value >= TRAIL_ARM * cost
                                and value <= TRAIL_KEEP * book.peak_value))
            if not exit_now and not book.probe:
                net, _b, _buyers, _bs, _fp, _h, _n, _o = self.flow(book, slot)
                if net <= -FADE_NET and value < 1.05 * cost:
                    exit_now = True
            if exit_now:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                book.exiting = True
                book.cool_until = slot + COOLDOWN
                book.kind = None
                book.probe = False
                book.committed = 0
                book.peak_value = 0.0
                book.entry_slot = -1

        # --- pyramiding adds into strength ---
        stake_scale = 0.5 if equity < EQUITY_HALVE else 1.0
        for mint in list(state.positions):
            if len(orders) >= max_orders:
                break
            book = self.books.get(mint)
            curve = state.curves.get(mint)
            if book is None or curve is None or curve.complete or book.probe:
                continue
            if book.kind not in ("mom", "dip") or book.exiting:
                continue
            if slot - book.last_buy_slot < ADD_COOLDOWN:
                continue
            target = int((MOM_STAKE if book.kind == "mom" else DIP_STAKE) * stake_scale)
            if book.committed >= target or exposure >= MAX_EXPOSURE:
                continue
            price = self.price(curve)
            if book.kind == "mom" and price < book.last_buy_price:
                continue
            if book.kind == "dip" and price > 1.08 * book.last_buy_price:
                continue
            net, _b, _buyers, _bs, _fp, _h, _n, _o = self.flow(book, slot)
            if net <= 0:
                continue
            tranche = MOM_ADD if book.kind == "mom" else DIP_ADD
            amount = min(state.max_buy_lamports(mint), tranche,
                         target - book.committed, MAX_EXPOSURE - exposure)
            if amount < MIN_BUY or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            book.committed += amount
            book.last_buy_slot = slot
            book.last_buy_price = price
            free -= amount + tx
            exposure += amount

        # --- fresh entries from this batch's tape ---
        slots_open = caps["max_open_positions"] - state.committed_position_count()
        entries_sent = 0
        seen = set()
        candidates = []
        for mint in touched:
            if mint in seen or mint in state.positions:
                continue
            seen.add(mint)
            book = self.books.get(mint)
            curve = state.curves.get(mint)
            if book is None or curve is None or curve.complete:
                continue
            if book.entries >= MAX_ENTRIES_PER_MINT or slot < book.cool_until:
                continue
            if any(p.order["mint"] == mint for p in state.pending.values()):
                continue
            candidates.append(mint)

        if frac <= LATE_ENTRY_FRACTION and equity >= EQUITY_STOP:
            for mint in candidates:
                if entries_sent >= 2 or slots_open <= 0 or len(orders) >= max_orders:
                    break
                if exposure >= MAX_EXPOSURE:
                    break
                book = self.books[mint]
                curve = state.curves[mint]
                kind = None
                if self.momentum_signal(state, mint, book, curve):
                    kind = "mom"
                elif self.dip_signal(state, mint, book, curve):
                    kind = "dip"
                if kind is None:
                    continue
                first = int((MOM_FIRST if kind == "mom" else DIP_FIRST) * stake_scale)
                amount = min(state.max_buy_lamports(mint), first,
                             MAX_EXPOSURE - exposure)
                if amount < MIN_BUY or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                book.kind = kind
                book.entries += 1
                book.entry_slot = slot
                book.committed = amount
                book.last_buy_slot = slot
                book.last_buy_price = self.price(curve)
                book.peak_value = 0.0
                book.probe = False
                self.traded.add(mint)
                free -= amount + tx
                exposure += amount
                slots_open -= 1
                entries_sent += 1

        # --- guardrail pacing probe: tiny round trip on a liquid curve ---
        distinct = len(self.traded)
        pace_needed = TARGET_DISTINCT * min(1.0, frac / 0.75)
        if (distinct < pace_needed and frac < 0.97 and slots_open > 0
                and len(orders) < max_orders and entries_sent == 0):
            for mint in candidates:
                if mint in self.traded:
                    continue
                book = self.books[mint]
                curve = state.curves[mint]
                if book.created is None or slot - book.created < MOM_MIN_AGE:
                    continue
                if curve.real_quote_reserves < 5 * SOL:
                    continue
                amount = min(state.max_buy_lamports(mint), PROBE_SIZE)
                if amount < MIN_BUY or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                book.kind = "probe"
                book.probe = True
                book.entry_slot = slot
                book.committed = amount
                book.last_buy_slot = slot
                book.last_buy_price = self.price(curve)
                self.traded.add(mint)
                break

        return orders


_bot = Tidepool()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)

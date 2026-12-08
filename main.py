"""Pump.fun 6H Paper Bot Sprint entry: absorption entries with milestone
pyramiding toward curve completion.

Protocol: agent-fun/replay/v2 (NDJSON). The harness sends a hello (seed, universe,
capital, caps, latency_slots, fees), then one batch per slot that carries universe
events (seq, slot, events, marks, fills, account), then done. The bot answers each
batch with one reply echoing its seq and carrying its orders.

Strategy, in one paragraph: on pump.fun most launches die within slots, and
buying the launch tape mostly buys the top of a 30-second pump. What separates
the coins that pay is absorption: a coin whose curve has taken in tens of SOL of
real buying has already survived the dump that kills most launches, and those
are the coins that can still complete the curve (a ~14.7x price from launch).
So this bot ignores launches and buys a coin the first time its real SOL
reserve crosses an absorption threshold, within a few hundred slots of its
create (late crossings are stale revivals that almost never complete). A
creator sell before the crossing does not disqualify a coin: among coins that
cross late enough to be tradeable at all, creator-sold ones complete as often
as the rest. Size then follows survival aggressively: every time the reserve
climbs another step above the last add's level, with price holding near its
peak and above entry, the bot buys the full 1%-of-reserve order cap again, so
the largest positions sit on the coins closest to completion, where the cap
also allows the largest orders. Exits protect the downside without amputating
the tail: a deep stop against blended cost, a trailing stop from the best
price seen, a cut for positions that show no follow-through in either value
or price, a partial take-profit at 3x that banks half and lets the rest ride,
and above a high reserve the position is simply ridden into the harness's
completion close. A coin exited mid-run may be re-entered once if it is still
absorbed, which recovers runners shaken out by a dip. A slow probe cycle
keeps the 20-counted-round-trips guardrail satisfied if absorption entries
ever run thin.

Deterministic: no clock, no randomness; iteration is over insertion-ordered
state fed by the batch stream, and ties break on the mint string.
"""

import json
import sys

SOL = 1_000_000_000
BPS = 10_000

PARAMS = {
    # absorption entry: first batch where real SOL reserve >= absorb_rq_sol
    "absorb_rq_sol": 25.0,
    "absorb_max_age": 600,      # slots since create; later crossings are stale revivals
    "skip_dev_sold": False,
    "stake0_sol": 1.0,          # first buy target (still capped at 1% of reserve)
    "min_buy_sol": 0.0105,      # smallest buy worth sending (>= counted-trip floor)
    "buy_slip_bps": 10000,
    "sell_slip_bps": 10000,
    # milestone adds: each reserve level crossed while held adds one tranche,
    # but only while the price holds above the entry price (survivors, not dips)
    "milestones_sol": (30.0, 40.0, 50.0, 60.0, 70.0, 80.0),
    "add_sol": 0.45,
    "add_delay": 2,             # slots between adds
    "add_min_vs_entry": 1.1,    # add only if price >= entry price * this
    "stake_max_sol": 5.0,       # per-position cost cap (scaled by equity/10 SOL)
    "deploy_frac": 0.95,        # max share of equity in open positions (cost basis)
    # continuous adds (v2): stack the full 1%-of-reserve cap every add_delay
    # slots while the reserve keeps climbing and price holds near its peak
    "add_mode": "continuous",
    "add_rq_step_sol": 2.0,     # reserve must exceed last add's reserve by this
    "add_peak_frac": 0.92,      # add only if price >= peak price * this
    "add_full_cap": True,       # buy the whole 1% cap (else add_sol)
    "max_adds": 8,              # hard cap on adds per position
    "reenter_min_rq_sol": 30.0,  # re-entry only on coins already this absorbed
    # exits
    "stop_loss": 0.25,          # exit if close value <= cost * (1-stop_loss)
    "trail_arm": 0.05,          # price trailing stop arms at entry*(1+trail_arm)
    "trail": 0.3,               # exit if price <= peak price * (1-trail)
    "tp1_mult": 3.0,            # partial take-profit multiple (0 = off)
    "tp1_frac": 0.5,
    "sl_after_tp1": -0.05,
    "tp_mult": 0.0,             # hard take-profit multiple (0 = never)
    "fade_window": 60,          # slots
    "fade_net_sol": 999.0,      # exit if net flow over fade window < -fade_net_sol
    "max_hold": 80,             # slots: exit if held longer with no value or price progress
    "hold_win_mult": 1.1,       # value must be below cost*this ...
    "hold_price_mult": 1.3,     # ... and price below entry*this, to cut a staller
    "ride_rq_sol": 65.0,        # at/above this real reserve, skip trail/time/fade exits
    "dev_sell_exit": False,
    "dev_sell_exit_min_sol": 0.5,  # creator sells smaller than this do not force an exit
    "reenter": True,            # allow a second entry after an exit if still absorbed
    "reenter_cooldown": 100,
    # equity drawdown guard (the run's guardrail caps drawdown at 50%):
    # past dd_hard everything is exited, entries pause for dd_cooldown
    # slots, and stakes resume at dd_post_scale of normal size
    "dd_hard": 0.46,
    "dd_cooldown": 150,
    "dd_post_scale": 0.8,
    # guardrail probes (only on coins too old to become absorption entries,
    # so a probe can never sit on a coin that is about to cross)
    "probe_sol": 0.012,
    "probe_min_rq_sol": 2.0,
    "probe_target_mints": 24,
    "probe_start_hours": 0.25,
    "probe_pace_hours": 4.0,
}


def ceil_div(a, b):
    return (a + b - 1) // b


def fee_of(amount, bps):
    return ceil_div(amount * bps, BPS)


def sell_proceeds(tokens, vq, vt, rq, fee_bps, creator_bps):
    """What selling `tokens` against reserves (vq, vt, rq) pays: curve output
    capped at the real quote reserve, minus curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    if q > rq:
        q = rq
    return q - fee_of(q, fee_bps) - fee_of(q, creator_bps)


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "create_price", "vq", "vt", "rq", "rt",
        "state_slot", "complete", "tape", "dev_sold", "buyers", "last_trade_slot",
        "fee_bps", "creator_bps", "entries", "cooldown_until", "off_q", "off_t",
        "dev_sell_big_slot",
    )

    def __init__(self, ev):
        self.mint = ev["mint"]
        self.create_slot = ev["slot"]
        self.creator = ev["creator"]
        self.vq = int(ev["virtual_quote_reserves"])
        self.vt = int(ev["virtual_token_reserves"])
        self.rq = 0
        self.rt = int(ev["real_token_reserves"])
        self.state_slot = ev["slot"]
        self.complete = False
        self.create_price = self.vq / self.vt if self.vt else 0.0
        self.tape = []  # (slot, is_buy, quote_lamports)
        self.dev_sold = False
        self.buyers = set()
        self.last_trade_slot = -1
        self.fee_bps = 95
        self.creator_bps = 30
        self.entries = 0
        self.cooldown_until = -1
        self.off_q = 0
        self.off_t = 0
        self.dev_sell_big_slot = -1

    def price(self):
        return self.vq / self.vt if self.vt else 0.0

    def reserves(self):
        """Reserves this bot meets: recorded shifted by its own net flow (harness rule)."""
        num, den = 1, 1
        if self.off_t > self.rt:
            num, den = self.rt, self.off_t
        if self.off_q < 0 and self.rq * den < num * (-self.off_q):
            num, den = self.rq, -self.off_q

        def scale(x):
            if num == den:
                return x
            return (x * num) // den if x >= 0 else -((-x * num) // den)

        q = scale(self.off_q)
        t = scale(self.off_t)
        return self.vq + q, self.vt - t, self.rq + q, self.rt - t


class Position:
    __slots__ = ("mint", "tokens", "cost", "first_fill_slot", "peak_value",
                 "last_add_slot", "milestones_hit", "took_tp1", "probe",
                 "entry_price", "peak_price", "last_add_rq")

    def __init__(self, mint, slot, probe=False):
        self.mint = mint
        self.tokens = 0
        self.cost = 0
        self.first_fill_slot = slot
        self.peak_value = 0
        self.last_add_slot = -10**9
        self.milestones_hit = 0
        self.took_tp1 = False
        self.probe = probe
        self.entry_price = 0.0
        self.peak_price = 0.0
        self.last_add_rq = 0.0


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.hello_msg = None
        self.caps = None
        self.tx_fee = 105_000
        self.cash = 0
        self.start_cash = 0
        self.coins = {}
        self.watch = []          # mints that may still cross the absorption threshold
        self.positions = {}
        self.pending = {}        # client_id -> dict(order info)
        self.counter = 0
        self.first_block_time = None
        self.cur_block_time = None
        self.counted_mints = set()
        self.trip_bought = {}
        self.probe_mint = None
        self.slot = 0
        self.peak_equity = 0
        self.dd_tripped = False
        self.dd_cooldown_until = -1

    # ------------------------------------------------------------ protocol
    def hello(self, msg):
        self.hello_msg = msg
        self.caps = msg["caps"]
        self.tx_fee = int(msg["fees"]["base_fee_lamports"]) + int(msg["fees"]["priority_fee_lamports"])
        self.cash = int(msg["capital"]["lamports"])
        self.start_cash = self.cash

    def done(self, msg):
        pass

    def _cid(self, prefix):
        self.counter += 1
        return f"{prefix}{self.counter}"

    # ------------------------------------------------------------ state intake
    def _on_event(self, e):
        kind = e["event"]
        if kind == "CreateEvent":
            if e["mint"] not in self.coins:
                self.coins[e["mint"]] = Coin(e)
                self.watch.append(e["mint"])
            return
        c = self.coins.get(e["mint"])
        if c is None:
            return
        if kind == "CompleteEvent":
            c.complete = True
            return
        # TradeEvent
        c.vq = int(e["virtual_quote_reserves"])
        c.vt = int(e["virtual_token_reserves"])
        c.rq = int(e["real_quote_reserves"])
        c.rt = int(e["real_token_reserves"])
        c.state_slot = e["slot"]
        c.last_trade_slot = e["slot"]
        fb = int(e["fee_basis_points"])
        if fb > 0:
            c.fee_bps = fb
            c.creator_bps = int(e["creator_fee_basis_points"])
        q = int(e["quote_amount"])
        is_buy = bool(e["is_buy"])
        c.tape.append((e["slot"], is_buy, q))
        if e["user"] == c.creator:
            if not is_buy:
                c.dev_sold = True
                if q >= float(self.p["dev_sell_exit_min_sol"]) * SOL:
                    c.dev_sell_big_slot = e["slot"]
        elif is_buy:
            c.buyers.add(e["user"])

    def _on_fill(self, f):
        cid = f["client_id"]
        mint = f["mint"]
        c = self.coins.get(mint)
        pend = self.pending.get(cid, {})
        if pend.get("probe") and f["status"] != "filled" and self.probe_mint == mint:
            self.probe_mint = None
        if f["status"] == "filled":
            fee = int(f["fee_lamports"])
            quote = int(f["quote_lamports"])
            tokens = int(f["token_amount"])
            if f["side"] == "buy":
                curve_q = quote - fee
                if c is not None:
                    c.off_q += curve_q
                    c.off_t += tokens
                pos = self.positions.get(mint)
                if pos is None:
                    pend = self.pending.get(cid, {})
                    pos = Position(mint, f["slot"], probe=bool(pend.get("probe")))
                    self.positions[mint] = pos
                    self.trip_bought[mint] = 0
                pos.tokens += tokens
                pos.cost += quote
                self.trip_bought[mint] = self.trip_bought.get(mint, 0) + quote
                pos.last_add_slot = f["decided_slot"]
                if c is not None and pos.entry_price <= 0:
                    vq, vt, rq, rt = c.reserves()
                    pos.entry_price = vq / vt if vt else 0.0
                    pos.peak_price = pos.entry_price
                    pos.last_add_rq = rq / SOL
            else:
                curve_q = quote + fee
                if c is not None:
                    c.off_q -= curve_q
                    c.off_t -= tokens
                pos = self.positions.get(mint)
                if pos is not None:
                    if pos.tokens > 0 and tokens < pos.tokens:
                        removed = (pos.cost * tokens) // pos.tokens
                    else:
                        removed = pos.cost
                    pos.tokens -= tokens
                    pos.cost -= removed
                    if pos.tokens <= 0:
                        self._close_trip(mint, f["slot"])
                        del self.positions[mint]
        self.pending.pop(cid, None)

    def _close_trip(self, mint, slot):
        bought = self.trip_bought.pop(mint, 0)
        if bought >= 10_000_000:
            self.counted_mints.add(mint)
        c = self.coins.get(mint)
        if c is not None:
            c.cooldown_until = slot + int(self.p["reenter_cooldown"])
        if self.probe_mint == mint:
            self.probe_mint = None

    # ------------------------------------------------------------ helpers
    def _net_flow(self, c, slot, window):
        net = 0
        lo = slot - window
        for (s, is_buy, q) in c.tape:
            if s <= lo:
                continue
            net += q if is_buy else -q
        return net

    def _prune_tape(self, c, slot):
        keep_from = slot - int(self.p["fade_window"]) - 5
        tape = c.tape
        i = 0
        while i < len(tape) and tape[i][0] <= keep_from:
            i += 1
        if i:
            del tape[:i]

    def _close_value(self, c, tokens):
        vq, vt, rq, rt = c.reserves()
        return sell_proceeds(tokens, vq, vt, rq, c.fee_bps, c.creator_bps)

    def _equity(self):
        e = self.cash
        for mint, pos in self.positions.items():
            c = self.coins.get(mint)
            if c is None or pos.tokens <= 0:
                continue
            v = self._close_value(c, pos.tokens) - self.tx_fee
            if v > 0:
                e += v
        return e

    def _committed(self):
        total = 0
        for pos in self.positions.values():
            total += pos.cost
        for pend in self.pending.values():
            if pend["side"] == "buy":
                total += pend["spend"] + self.tx_fee
        return total

    def _inflight_spend(self):
        total = 0
        for pend in self.pending.values():
            total += pend["spend"] + self.tx_fee
        return total

    def _free_slots(self):
        used = len(self.positions)
        for pend in self.pending.values():
            if pend["side"] == "buy" and pend["mint"] not in self.positions:
                used += 1
        return self.caps["max_open_positions"] - used

    def _max_buy(self, c):
        vq, vt, rq, rt = c.reserves()
        return (rq * self.caps["max_order_bps_of_real_reserve"]) // BPS

    def _pending_side(self, mint, side):
        return any(p["side"] == side and p["mint"] == mint for p in self.pending.values())

    def _affordable(self, amount, equity):
        if self.cash - self._inflight_spend() < amount + self.tx_fee + 200_000:
            return False
        return self._committed() + amount <= equity * float(self.p["deploy_frac"])

    def _buy_order(self, mint, amount, probe=False):
        cid = self._cid("b")
        self.pending[cid] = dict(side="buy", mint=mint, spend=amount, probe=probe)
        return {"side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": int(self.p["buy_slip_bps"])}

    # ------------------------------------------------------------ decisions
    def batch(self, msg):
        slot = msg["slot"]
        self.slot = slot
        self.cash = int(msg["account"]["cash_lamports"])
        acct = {p["mint"]: p for p in msg["account"]["positions"]}
        for mint in list(self.positions.keys()):
            if mint not in acct:
                self._close_trip(mint, slot)
                del self.positions[mint]
        for e in msg["events"]:
            bt = e.get("block_time")
            if bt is not None:
                if self.first_block_time is None:
                    self.first_block_time = bt
                self.cur_block_time = bt
            self._on_event(e)
        for f in msg["fills"]:
            self._on_fill(f)
        for mint, p in acct.items():
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(mint, slot)
                self.positions[mint] = pos
                self.trip_bought.setdefault(mint, int(p["cost_lamports"]))
            pos.tokens = int(p["token_amount"])
            pos.cost = int(p["cost_lamports"])

        orders = []
        budget = self.caps["max_orders_per_batch"]
        equity = self._equity()
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity > 0 else 0.0
        dd_exit_all = drawdown >= float(self.p["dd_hard"]) and not self.dd_tripped
        if dd_exit_all:
            self.dd_tripped = True
            self.dd_cooldown_until = slot + int(self.p["dd_cooldown"])
            self.peak_equity = equity
        dd_cooling = slot < self.dd_cooldown_until
        scale = equity / self.start_cash if self.start_cash else 1.0
        scale = min(2.0, max(0.25, scale))
        if self.dd_tripped:
            scale *= float(self.p["dd_post_scale"])

        # ---- exits
        for mint in sorted(self.positions.keys()):
            if len(orders) >= budget:
                break
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or pos.tokens <= 0 or c.complete:
                continue
            if self._pending_side(mint, "sell"):
                continue
            if dd_exit_all and not pos.probe:
                decision = ("full", 1.0)
            else:
                decision = self._exit_decision(c, pos, slot)
            if decision is None:
                continue
            kind, frac = decision
            tokens = pos.tokens if kind == "full" else int(pos.tokens * frac)
            if tokens <= 0:
                continue
            cid = self._cid("s")
            orders.append({"side": "sell", "client_id": cid, "mint": mint,
                           "token_amount": str(tokens),
                           "max_slippage_bps": int(self.p["sell_slip_bps"])})
            self.pending[cid] = dict(side="sell", mint=mint, spend=0)
            if kind == "partial":
                pos.took_tp1 = True
                pos.peak_value = 0

        # ---- adds: stack size onto coins whose reserve keeps climbing
        milestones = [float(x) for x in self.p["milestones_sol"]]
        continuous = self.p["add_mode"] == "continuous"
        for mint in sorted(self.positions.keys()) if not dd_cooling else []:
            if len(orders) >= budget:
                break
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or c.complete or pos.probe:
                continue
            if not continuous and pos.milestones_hit >= len(milestones):
                continue
            if pos.milestones_hit >= int(self.p["max_adds"]):
                continue
            if slot - pos.last_add_slot < int(self.p["add_delay"]):
                continue
            if self._pending_side(mint, "buy") or self._pending_side(mint, "sell"):
                continue
            if c.dev_sell_big_slot > pos.first_fill_slot:
                continue
            vq, vt, rq, rt = c.reserves()
            price = vq / vt if vt else 0.0
            if price > pos.peak_price:
                pos.peak_price = price
            if continuous:
                # add only on continuation: reserve above the last add's level
                # by a step, price holding near its peak (not rolling over)
                if rq / SOL < pos.last_add_rq + float(self.p["add_rq_step_sol"]):
                    continue
                if pos.peak_price > 0 and price < pos.peak_price * float(self.p["add_peak_frac"]):
                    continue
            else:
                if rq / SOL < milestones[pos.milestones_hit]:
                    continue
            if pos.entry_price > 0 and price < pos.entry_price * float(self.p["add_min_vs_entry"]):
                continue
            stake_max = int(self.p["stake_max_sol"] * SOL * scale)
            if pos.cost >= stake_max:
                continue
            tranche = self._max_buy(c) if self.p["add_full_cap"] else int(self.p["add_sol"] * SOL * scale)
            amount = min(self._max_buy(c), tranche, stake_max - pos.cost)
            if amount < int(self.p["min_buy_sol"] * SOL):
                continue
            if not self._affordable(amount, equity):
                continue
            orders.append(self._buy_order(mint, amount))
            pos.milestones_hit += 1
            pos.last_add_slot = slot
            pos.last_add_rq = rq / SOL

        # ---- absorption entries
        self._prune_watch(slot)
        candidates = []
        for mint in self.watch if not dd_cooling else []:
            c = self.coins[mint]
            if mint in self.positions or c.complete:
                continue
            if c.entries >= (2 if self.p["reenter"] else 1):
                continue
            if slot < c.cooldown_until:
                continue
            if self._absorb_ok(c, slot):
                vq, vt, rq, rt = c.reserves()
                candidates.append((rq, mint))
        candidates.sort(key=lambda x: (-x[0], x[1]))
        for rq, mint in candidates:
            if len(orders) >= budget:
                break
            if self._free_slots() <= 0:
                break
            c = self.coins[mint]
            amount = min(self._max_buy(c), int(self.p["stake0_sol"] * SOL * scale))
            if amount < int(self.p["min_buy_sol"] * SOL):
                continue
            if not self._affordable(amount, equity):
                continue
            orders.append(self._buy_order(mint, amount))
            c.entries += 1
            # milestones already passed at entry count as hit (no instant catch-up adds)
            pos_milestones = sum(1 for m in milestones if rq / SOL >= m)
            self._entry_milestones = getattr(self, "_entry_milestones", {})
            self._entry_milestones[mint] = pos_milestones

        # apply entry milestone baselines to freshly opened positions
        em = getattr(self, "_entry_milestones", {})
        for mint, pos in self.positions.items():
            if mint in em and pos.milestones_hit == 0 and pos.cost > 0:
                pos.milestones_hit = em.pop(mint)

        # ---- guardrail probes
        if len(orders) < budget:
            probe = self._probe_order(slot)
            if probe is not None:
                orders.append(probe)

        if slot % 50 == 0:
            for mint in list(self.watch):
                self._prune_tape(self.coins[mint], slot)
            for mint in self.positions:
                if mint in self.coins:
                    self._prune_tape(self.coins[mint], slot)

        return {"type": "reply", "seq": msg["seq"], "orders": orders}

    def _prune_watch(self, slot):
        max_age = int(self.p["absorb_max_age"])
        self.watch = [m for m in self.watch
                      if slot - self.coins[m].create_slot <= max_age and not self.coins[m].complete]

    def _absorb_ok(self, c, slot):
        p = self.p
        if slot - c.create_slot > int(p["absorb_max_age"]):
            return False
        if p["skip_dev_sold"] and c.dev_sold:
            return False
        vq, vt, rq, rt = c.reserves()
        if rq / SOL < float(p["absorb_rq_sol"]):
            return False
        if c.entries >= 1 and rq / SOL < float(p["reenter_min_rq_sol"]):
            return False
        if self._max_buy(c) < int(p["min_buy_sol"] * SOL):
            return False
        return True

    def _exit_decision(self, c, pos, slot):
        """None to hold, ("full", 1.0) to exit, ("partial", frac) for the tp1 sale."""
        p = self.p
        if pos.probe:
            return ("full", 1.0)
        value = self._close_value(c, pos.tokens) - self.tx_fee
        if value > pos.peak_value:
            pos.peak_value = value
        cost = pos.cost
        if cost <= 0:
            return None
        if p["dev_sell_exit"] and c.dev_sell_big_slot > pos.first_fill_slot:
            return ("full", 1.0)
        sl = float(p["sl_after_tp1"]) if pos.took_tp1 else float(p["stop_loss"])
        if value <= cost * (1.0 - sl):
            return ("full", 1.0)
        tp = float(p["tp_mult"])
        if tp > 0 and value >= cost * tp:
            return ("full", 1.0)
        tp1 = float(p["tp1_mult"])
        if tp1 > 0 and not pos.took_tp1 and value >= cost * tp1:
            return ("partial", float(p["tp1_frac"]))
        vq, vt, rq, rt = c.reserves()
        price = vq / vt if vt else 0.0
        if price > pos.peak_price:
            pos.peak_price = price
        riding = rq / SOL >= float(p["ride_rq_sol"])
        if not riding:
            if pos.entry_price > 0 and pos.peak_price >= pos.entry_price * (1.0 + float(p["trail_arm"])) and \
                    price <= pos.peak_price * (1.0 - float(p["trail"])):
                return ("full", 1.0)
            if self._net_flow(c, slot, int(p["fade_window"])) < -float(p["fade_net_sol"]) * SOL:
                return ("full", 1.0)
            if slot - pos.first_fill_slot > int(p["max_hold"]) and \
                    value < cost * float(p["hold_win_mult"]) and \
                    pos.entry_price > 0 and \
                    price < pos.entry_price * float(p["hold_price_mult"]):
                return ("full", 1.0)
        return None

    def _probe_order(self, slot):
        p = self.p
        if len(self.counted_mints) >= int(p["probe_target_mints"]):
            return None
        if self.first_block_time is None or self.cur_block_time is None:
            return None
        elapsed_h = (self.cur_block_time - self.first_block_time) / 3600.0
        if elapsed_h < float(p["probe_start_hours"]):
            return None
        expected = int(p["probe_target_mints"]) * min(1.0, elapsed_h / float(p["probe_pace_hours"]))
        if len(self.counted_mints) >= expected:
            return None
        if self.probe_mint is not None or self._free_slots() < 2:
            return None
        best = None
        best_rq = 0
        for mint, c in self.coins.items():
            if mint in self.positions or c.complete or mint in self.counted_mints:
                continue
            if slot - c.create_slot <= int(p["absorb_max_age"]):
                continue
            if c.state_slot < slot - 2000:
                continue
            vq, vt, rq, rt = c.reserves()
            if rq > best_rq and rq / SOL >= float(p["probe_min_rq_sol"]):
                if self._max_buy(c) >= int(p["probe_sol"] * SOL):
                    best = mint
                    best_rq = rq
        if best is None:
            return None
        amount = int(p["probe_sol"] * SOL)
        if self.cash - self._inflight_spend() < amount + self.tx_fee + 200_000:
            return None
        self.probe_mint = best
        return self._buy_order(best, amount, probe=True)


def make_bot(params=None):
    return Bot(params)


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        t = msg.get("type")
        if t == "hello":
            bot.hello(msg)
        elif t == "batch":
            reply = bot.batch(msg)
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif t == "done":
            bot.done(msg)
            break


if __name__ == "__main__":
    main()

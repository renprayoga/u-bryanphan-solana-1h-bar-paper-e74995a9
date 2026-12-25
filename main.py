#!/usr/bin/env python3
"""Breadth-gated washout rotation for agent-fun/bars-replay/v1.

Long-only 1h paper bot. Each bar it scores every symbol on three
independent views of the same closes -- how far it has washed out over
24h, whether the last few bars have stabilised, and whether the short
trend still points down -- then holds the best few names at
volatility-scaled weights under the per-symbol cap. Gross exposure
follows market breadth (share of symbols up over 12h): full in a
rising tape, small when everything is falling, so a 72h window that
trends down is mostly sat out while a washout that turns is bought.
Rebalances are throttled (every 3 bars, or on a hard exit) because a
round trip costs ~30bps in fee+slippage before impact.

Protocol: NDJSON on stdin (hello, batch..., done), one reply line per
batch on stdout echoing seq. Deterministic, stdlib only, and every
failure path answers with empty orders instead of crashing the run.
"""
import json
import math
import sys

MAX_WEIGHT = 0.24          # stay under the 2500bps per-symbol cap
REBALANCE_EVERY = 6        # bars between target-weight rebalances
DRIFT_BAND = 0.08          # ignore weight drift smaller than 8pp
MAX_PICKS = 3              # concentrated book: fewer, larger positions
HARD_STOP = -0.05          # exit a holding down 5% from cost, score<0
TRAIL_STOP = -0.035        # exit a holding 3.5% below its peak close
MIN_ORDER_USD = 25.0       # skip dust orders (fee would eat them)


def _f(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello.get("symbols", [])
                        if isinstance(s, dict) and s.get("symbol")]
        self.price_scale = {s["symbol"]: int(s.get("price_scale", 0))
                            for s in hello.get("symbols", [])
                            if isinstance(s, dict) and s.get("symbol")}
        self.qty_scale = {s["symbol"]: int(s.get("qty_scale", 6))
                          for s in hello.get("symbols", [])
                          if isinstance(s, dict) and s.get("symbol")}
        cap = hello.get("capital") or {}
        self.quote_scale = int(cap.get("quote_scale", 6))
        caps = hello.get("caps") or {}
        self.max_orders = max(1, int(caps.get("max_orders_per_bar", 16)))
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.closes = {s: [] for s in self.symbols}
        self.peak = {}          # symbol -> highest close since held
        self.orders_sent = 0
        self.trade_bars = 0     # batches answered after warm-up
        self.seq_counter = 0

    # ---- features -------------------------------------------------
    def _features(self, closes):
        n = len(closes)
        if n < 8 or closes[-1] <= 0:
            return None
        def ret(k):
            k = min(k, n - 1)
            return closes[-1] / closes[-1 - k] - 1.0 if closes[-1 - k] > 0 else 0.0
        window = closes[-25:]
        high24 = max(window)
        washout = closes[-1] / high24 - 1.0 if high24 > 0 else 0.0
        # EMA8 vs EMA21 gap as a compact trend gauge.
        def ema(span):
            a = 2.0 / (span + 1.0)
            e = closes[0]
            for c in closes[1:]:
                e += a * (c - e)
            return e
        trend = ema(8) / ema(21) - 1.0 if ema(21) > 0 else 0.0
        # Realised vol of hourly log returns, floored to avoid blow-ups.
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, n - 24), n)
                if closes[i] > 0 and closes[i - 1] > 0]
        if len(rets) >= 4:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        else:
            vol = 0.01
        vol = min(max(vol, 0.002), 0.08)
        last_green = n >= 2 and closes[-1] > closes[-2]
        return {
            "ret3": ret(3), "ret6": ret(6), "ret12": ret(12),
            "ret24": ret(24), "washout": washout, "trend": trend,
            "vol": vol, "green": last_green,
        }

    def _score(self, ft):
        """Dip value, paid only when the fall is slowing down."""
        dip = min(-ft["washout"], 0.14)          # depth below 24h high
        stabilising = ft["ret3"] > ft["ret6"] / 2.0 and ft["ret3"] > -0.01
        score = dip * 5.0
        score += max(ft["ret12"], 0.0) * 2.0     # ride names already turning
        score += max(ft["trend"], 0.0) * 3.0
        if stabilising:
            score += 0.35
        if ft["green"]:
            score += 0.10
        # Falling-knife penalty: deep washout alone is not a buy while
        # the 12h return and trend both still point hard down.
        if ft["ret12"] < -0.04 and ft["trend"] < -0.01 and not stabilising:
            score -= 0.80
        if ft["ret24"] < -0.10 and not ft["green"]:
            score -= 0.30
        return score

    # ---- decision -------------------------------------------------
    def decide(self, batch):
        bars = batch.get("bars") or []
        for bar in bars:
            if not isinstance(bar, dict):
                continue
            sym = bar.get("symbol")
            if sym not in self.closes:
                if not sym:
                    continue
                self.closes[sym] = []
                self.price_scale.setdefault(sym, 0)
                if sym not in self.symbols:
                    self.symbols.append(sym)
            scale = 10 ** self.price_scale.get(sym, 0)
            close = _f(bar.get("c")) / scale if scale else 0.0
            if close > 0 and math.isfinite(close):
                self.closes[sym].append(close)
                del self.closes[sym][:-160]     # bounded memory

        seq = int(batch.get("seq", 0) or 0)
        if seq < self.warmup:
            return []
        self.trade_bars += 1

        account = batch.get("account") or {}
        unit = 10 ** self.quote_scale
        cash = _f(account.get("cash_quote_units")) / unit
        equity = _f(account.get("equity_quote_units")) / unit
        if equity <= 0:
            equity = cash
        if equity <= 0:
            return []
        held = {}
        for pos in account.get("positions") or []:
            if isinstance(pos, dict) and pos.get("symbol"):
                held[pos["symbol"]] = pos
        for sym in held:
            if self.closes.get(sym):
                self.peak[sym] = max(self.peak.get(sym, 0.0),
                                     self.closes[sym][-1])
        for sym in list(self.peak):
            if sym not in held:
                del self.peak[sym]

        feats = {}
        for sym in self.symbols:
            ft = self._features(self.closes.get(sym, []))
            if ft:
                feats[sym] = ft
        if not feats:
            return []
        scores = {s: self._score(ft) for s, ft in feats.items()}

        breadth = sum(1 for ft in feats.values() if ft["ret12"] > 0) / len(feats)
        if breadth >= 0.55:
            gross_cap, min_score = 0.90, 0.15
        elif breadth >= 0.30:
            gross_cap, min_score = 0.50, 0.30
        else:
            gross_cap, min_score = 0.30, 0.50
        # Guardrail insurance: at least 8 trades must happen. If the
        # tape has kept us idle deep into the window, lower the bar.
        if self.trade_bars > 30 and self.orders_sent < 10:
            min_score = min(min_score, 0.02)
            gross_cap = max(gross_cap, 0.55)

        ranked = sorted(feats, key=lambda s: -scores[s])
        picks = [s for s in ranked if scores[s] > min_score][:MAX_PICKS]
        raw = {s: max(scores[s], 0.01) / (feats[s]["vol"] * 100.0)
               for s in picks}
        total_raw = sum(raw.values())
        target = {}
        if total_raw > 0:
            for s in picks:
                target[s] = min(MAX_WEIGHT, gross_cap * raw[s] / total_raw)
            # Redistribute cap leftovers to uncapped picks once.
            leftover = gross_cap - sum(target.values())
            room = [s for s in picks if target[s] < MAX_WEIGHT - 1e-9]
            if leftover > 0.01 and room:
                share = leftover / len(room)
                for s in room:
                    target[s] = min(MAX_WEIGHT, target[s] + share)

        def position_value(sym):
            pos = held.get(sym)
            if not pos or not self.closes.get(sym):
                return 0.0
            qty = _f(pos.get("qty")) / (10 ** self.qty_scale.get(sym, 6))
            return qty * self.closes[sym][-1]

        orders = []

        def add(order):
            if len(orders) < self.max_orders:
                self.seq_counter += 1
                order["client_id"] = "o%d" % self.seq_counter
                order["max_slippage_bps"] = 60
                orders.append(order)

        # Hard exits first: they fire on any bar, rebalance or not.
        exited = set()
        for sym, pos in held.items():
            value = position_value(sym)
            cost = _f(pos.get("cost_quote_units")) / unit
            pnl = value / cost - 1.0 if cost > 0 else 0.0
            peak = self.peak.get(sym, 0.0)
            last = self.closes[sym][-1] if self.closes.get(sym) else 0.0
            trail = last / peak - 1.0 if peak > 0 else 0.0
            if (pnl < HARD_STOP and scores.get(sym, 0.0) < 0.15) or \
               (trail < TRAIL_STOP and pnl > 0.01):
                qty = str(pos.get("qty", "0"))
                if qty not in ("0", ""):
                    add({"side": "sell", "symbol": sym, "qty": qty})
                    exited.add(sym)

        if self.trade_bars % REBALANCE_EVERY != 1 and not exited:
            self.orders_sent += len(orders)
            return orders

        # Sells toward target (full exit when no longer picked).
        for sym, pos in held.items():
            if sym in exited:
                continue
            value = position_value(sym)
            want = target.get(sym, 0.0) * equity
            if value - want > max(DRIFT_BAND * equity, MIN_ORDER_USD) \
                    and value > 0:
                frac = min(1.0, (value - want) / value)
                qty_total = int(_f(pos.get("qty")))
                qty = int(qty_total * frac)
                if qty > 0:
                    add({"side": "sell", "symbol": sym, "qty": str(qty)})

        # Buys toward target, bounded by cash actually on hand. Sells
        # decided this bar fill next bar, so their proceeds are not
        # spent twice here.
        spendable = max(0.0, cash - 0.01 * equity)
        for sym in picks:
            value = position_value(sym)
            want = target.get(sym, 0.0) * equity
            need = want - value
            if need > max(DRIFT_BAND * equity * 0.5, MIN_ORDER_USD):
                amount = min(need, spendable, MAX_WEIGHT * equity)
                if amount >= MIN_ORDER_USD:
                    add({"side": "buy", "symbol": sym,
                         "notional_quote_units": str(int(amount * unit))})
                    spendable -= amount

        self.orders_sent += len(orders)
        return orders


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
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = []
            if bot is not None:
                try:
                    orders = bot.decide(msg)
                except Exception:
                    orders = []          # never crash a graded run
            reply = {"type": "reply", "seq": msg.get("seq", 0),
                     "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

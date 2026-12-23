#!/usr/bin/env python3
"""Contract + behaviour tests for Tidegate on synthetic hourly bars.

Simulates the bars-replay/v1 harness: one hello, then batch messages,
expecting exactly one reply per batch. Fills are modelled at the bar
close with a 0.1% cost per side so positions, cash and equity evolve
like the real replay (minus its one-bar lag, which only delays fills).
"""
import json
import math
import subprocess
import sys

SYMBOLS = ["SOL", "RAY", "WIF", "POPCAT", "JITOSOL", "WETH", "FARTCOIN"]
START_CASH = 10_000 * 10 ** 6          # 10,000 USDC in quote units


def price_path(kind, sym_index, bars=72):
    """Deterministic synthetic closes (floats) per scenario."""
    base = 100.0 + 17 * sym_index
    out = []
    for t in range(bars):
        if kind == "uptrend":
            drift = 0.004 + 0.001 * ((sym_index + t // 18) % 3)
            price = base * math.exp(drift * t) * (1 + 0.01 * math.sin(t / 5 + sym_index))
        elif kind == "washout":
            # Hard fall for 30 bars, then a grinding recovery.
            if t < 30:
                price = base * math.exp(-0.012 * t)
            else:
                price = base * math.exp(-0.36 + 0.009 * (t - 30))
            price *= 1 + 0.008 * math.sin(t / 4 + sym_index)
        elif kind == "crash":
            price = base * math.exp(-0.02 * t)
        else:  # flat
            price = base * (1 + 0.002 * math.sin(t / 6 + sym_index))
        out.append(price)
    return out


def run_bot(kind):
    paths = {s: price_path(kind, i) for i, s in enumerate(SYMBOLS)}
    proc = subprocess.Popen(
        [sys.executable, "main.py"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True)
    cash = float(START_CASH)
    positions = {}                     # sym -> qty (float, whole units)
    replies, all_orders = [], []

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    send({"type": "hello",
          "capital": {"quote_scale": 6},
          "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                      for s in SYMBOLS]})
    for seq in range(72):
        equity = cash + sum(positions[s] * paths[s][seq] * 10 ** 6
                            for s in positions)
        send({"type": "batch", "seq": seq,
              "bars": [{"symbol": s,
                        "c": str(int(paths[s][seq] * 10 ** 6)),
                        "c_depth": [str(50_000_000 * 10 ** 6)]}
                       for s in SYMBOLS],
              "account": {
                  "equity_quote_units": str(int(equity)),
                  "cash_quote_units": str(int(cash)),
                  "positions": [
                      {"symbol": s,
                       "qty": str(int(positions[s] * 10 ** 6)),
                       "cost_quote_units": "0"}
                      for s in sorted(positions) if positions[s] > 0],
              }})
        line = proc.stdout.readline()
        assert line, "no reply for batch %d" % seq
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        replies.append(reply)
        for order in reply["orders"]:
            all_orders.append((seq, order, equity))
            price = paths[order["symbol"]][seq]
            if order["side"] == "buy":
                notional = int(order["notional_quote_units"])
                assert 0 < notional <= 0.23 * equity, order
                assert notional <= cash + 1, order
                cash -= notional
                positions[order["symbol"]] = positions.get(
                    order["symbol"], 0.0) + notional * 0.999 / (price * 10 ** 6)
            else:
                assert order["side"] == "sell", order
                qty = int(order["qty"]) / 10 ** 6
                held = positions.get(order["symbol"], 0.0)
                assert 0 < qty <= held * 1.001 + 1e-9, (order, held)
                cash += qty * price * 10 ** 6 * 0.999
                positions[order["symbol"]] = held - qty
    send({"type": "done"})
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    final_equity = cash + sum(positions[s] * paths[s][-1] * 10 ** 6
                              for s in positions if positions[s] > 0)
    return replies, all_orders, final_equity


def check_schema(all_orders):
    ids = set()
    for _seq, order, _eq in all_orders:
        assert order["side"] in ("buy", "sell")
        assert order["symbol"] in SYMBOLS
        assert order["max_slippage_bps"] == 100
        assert order["client_id"] not in ids
        ids.add(order["client_id"])
        if order["side"] == "buy":
            assert int(order["notional_quote_units"]) >= 1_000_000
            assert "qty" not in order
        else:
            assert int(order["qty"]) > 0
            assert "notional_quote_units" not in order


def main():
    for kind in ("uptrend", "washout", "crash", "flat"):
        replies, orders, equity = run_bot(kind)
        assert len(replies) == 72
        assert all(len(r["orders"]) <= 12 for r in replies)
        check_schema(orders)
        print("%-8s orders=%3d final_equity=%.2f USDC"
              % (kind, len(orders), equity / 10 ** 6))

    # Determinism: identical bars, byte-identical replies.
    first, _, _ = run_bot("washout")
    second, _, _ = run_bot("washout")
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    print("deterministic: identical replies on replay")

    # Participation: an uptrend must actually be traded, not sat out.
    _r, orders, equity = run_bot("uptrend")
    assert len(orders) >= 8, len(orders)
    assert equity > START_CASH, equity
    print("uptrend participation + profit: ok (%d orders)" % len(orders))

    # Capital preservation: a straight crash must lose far less than
    # buy-and-hold (which would end near 24% of start).
    _r, _o, equity = run_bot("crash")
    assert equity > 0.65 * START_CASH, equity
    print("crash drawdown brake: ok (kept %.1f%%)"
          % (100.0 * equity / START_CASH))
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()

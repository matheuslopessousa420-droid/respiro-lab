import json
import time
import urllib.request
import urllib.parse
from pathlib import Path
from decimal import Decimal

CFG = json.loads(Path("config.json").read_text())
DB = Path("data/historico.json")
MIN = 60000

def candles(symbol, interval, start, end):
    step = MIN if interval == "1m" else 1000
    result = []
    while start < end:
        params = urllib.parse.urlencode({
            "symbol": symbol,
            "interval": interval,
            "startTime": start,
            "endTime": end - 1,
            "limit": 1000
        })
        url = CFG["api_url"] + "/api/v3/klines?" + params

        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=30) as r:
                    rows = json.load(r)
                if not isinstance(rows, list):
                    raise RuntimeError(str(rows))
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)

        if not rows:
            raise RuntimeError("Dados indisponiveis")

        for row in rows:
            result.append({
                "t": int(row[0]),
                "o": Decimal(row[1]),
                "c": Decimal(row[4]),
                "trades": int(row[8])
            })

        start = int(rows[-1][0]) + step
        time.sleep(0.15)

    return result


def mcginley(values, n):
    output = [None] * len(values)
    if len(values) < n:
        return output

    m = sum(values[:n]) / n
    output[n - 1] = m

    for i in range(n, len(values)):
        p = values[i]
        m += (p - m) / (n * (p / m) ** 4)
        output[i] = m

    return output


def color(c):
    return int(c["c"] > c["o"]) - int(c["c"] < c["o"])


def body(c):
    return abs(c["c"] - c["o"])


def signal(rows, fast, slow, i):
    r = CFG["respiro_candles"]
    n = CFG["min_trend_candles"]

    if i < r + n or fast[i] is None or slow[i] is None:
        return 0

    d = int(fast[i] > slow[i]) - int(fast[i] < slow[i])

    if d == 0 or color(rows[i]) != d:
        return 0

    if abs(fast[i] - slow[i]) < Decimal(str(CFG["min_distance"])):
        return 0

    pullback = rows[i-r:i]
    trend = rows[i-r-n:i-r]

    if not all(color(c) == -d for c in pullback):
        return 0

    if not all(color(c) == d for c in trend):
        return 0

    if CFG["confirmation_body_larger"]:
        if body(rows[i]) <= max(body(c) for c in pullback):
            return 0

    return d


def simulate(symbol, direction, entry, delay, prices):
    operations = []
    profit = Decimal("0")
    payout = Decimal(str(CFG["payout"]))

    for gale in range(CFG["max_gales"] + 1):
        t = entry + gale * MIN
        start = t + delay * 1000
        end = t + MIN - 1000

        if start not in prices or end not in prices:
            raise RuntimeError("Dados de 1s incompletos")

        entry_price = prices[start]["o"]
        exit_price = prices[end]["c"]

        stake = Decimal(str(CFG["stake"])) * (
            CFG["gale_multiplier"] ** gale
        )

        win = (exit_price - entry_price) * direction > 0
        net = stake * payout if win else -stake
        profit += net

        operations.append({
            "gale": gale,
            "entry_time": start,
            "expiry_time": t + MIN,
            "entry_price": str(entry_price),
            "exit_price": str(exit_price),
            "entry_second_trades": prices[start]["trades"],
            "stake": float(stake),
            "result": "WIN" if win else "LOSS",
            "profit": float(net)
        })

        if win:
            break

    return {
        "id": f"{symbol}-{entry}-{delay}",
        "symbol": symbol,
        "direction": "CALL" if direction == 1 else "PUT",
        "signal_time": entry,
        "delay": delay,
        "result": (
            "WIN" if operations[-1]["result"] == "WIN"
            else "LOSS"
        ),
        "profit": float(profit),
        "operations": operations
    }


def main():
    DB.parent.mkdir(exist_ok=True)

    if DB.exists():
        state = json.loads(DB.read_text())
    else:
        state = {"cursor": {}, "cycles": []}

    now = int(time.time() * 1000)
    closed = now // MIN * MIN

    # Aguarda o fechamento de todos os gales.
    cutoff = closed - (CFG["max_gales"] + 1) * MIN

    existing = {c["id"] for c in state["cycles"]}

    for symbol in CFG["symbols"]:
        start = state["cursor"].get(
            symbol, cutoff - 60 * MIN
        )

        if start > cutoff:
            continue

        # Limita cada lote a seis horas.
        end = min(cutoff, start + 360 * MIN)

        rows = candles(
            symbol, "1m",
            start - 500 * MIN,
            end
        )

        for a, b in zip(rows, rows[1:]):
            if b["t"] - a["t"] != MIN:
                raise RuntimeError("Lacuna nos candles M1")

        if not rows or rows[-1]["t"] != end - MIN:
            raise RuntimeError("Candles M1 incompletos")

        closes = [c["c"] for c in rows]
        fast = mcginley(closes, CFG["mcginley_fast"])
        slow = mcginley(closes, CFG["mcginley_slow"])

        for i, row in enumerate(rows):
            entry = row["t"] + MIN

            if not start <= entry <= end:
                continue

            direction = signal(rows, fast, slow, i)

            if not direction:
                continue

            seconds = candles(
                symbol, "1s", entry,
                entry + (CFG["max_gales"] + 1) * MIN
            )

            prices = {c["t"]: c for c in seconds}

            for delay in CFG["entry_delays_seconds"]:
                cycle = simulate(
                    symbol, direction, entry, delay, prices
                )

                if cycle["id"] not in existing:
                    state["cycles"].append(cycle)
                    existing.add(cycle["id"])
                    print(cycle["id"], cycle["result"],
                          cycle["profit"])

        state["cursor"][symbol] = end + MIN

    state["cycles"].sort(
        key=lambda c: (c["signal_time"], c["symbol"], c["delay"])
    )

    temp = DB.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2))
    temp.replace(DB)

    print("Total de ciclos simulados:", len(state["cycles"]))

    for delay in CFG["entry_delays_seconds"]:
        cycles = [c for c in state["cycles"] if c["delay"] == delay]
        wins = sum(c["result"] == "WIN" for c in cycles)
        profit = sum(c["profit"] for c in cycles)

        print(
            f"Atraso {delay}s | Ciclos: {len(cycles)}"
            f" | Wins: {wins} | Lucro: R$ {profit:.2f}"
            f" | Banca: R$ {CFG['initial_balance'] + profit:.2f}"
        )


if __name__ == "__main__":
    main()

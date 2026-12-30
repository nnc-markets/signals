"""Scans 15-minute candles with six strategies, writes signals.json, sends ntfy alerts."""
import json, os, time, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# name: (Yahoo Finance ticker, decimals)
MARKETS = {"XAUUSD": ("GC=F", 2), "BTCUSD": ("BTC-USD", 2), "GBPUSD": ("GBPUSD=X", 5),
           "EURUSD": ("EURUSD=X", 5), "USDJPY": ("JPY=X", 3), "GBPJPY": ("GBPJPY=X", 3),
           "EURJPY": ("EURJPY=X", 3), "NAS100": ("NQ=F", 1), "USOIL": ("CL=F", 2)}
BAR = 900          # seconds in a 15m candle
FRESH = 2700       # only alert if the candle closed under 45 minutes ago
STRATEGIES = {"fib": "Fib 0.71", "crt": "CRT", "smc": "SMC", "mss": "Structure Shift",
              "crtsmc": "CRT+SMC", "ny": "NY Session"}
WAIT = 32          # a limit order expires after 32 candles (8 hours)
NY = ZoneInfo("America/New_York")

def fetch(ticker, now):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=15m&range=60d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        res = json.load(r)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    return [(t, h, l, c) for t, h, l, c in zip(res["timestamp"], q["high"], q["low"], q["close"])
            if None not in (h, l, c) and t % BAR == 0 and t + BAR <= now]   # closed candles only

def atr14(bars):
    out, prev = [], bars[0][3]
    for _, h, l, c in bars:
        tr = max(h - l, abs(h - prev), abs(l - prev))
        out.append(tr if not out else (out[-1] * 13 + tr) / 14)
        prev = c
    return out

def setup(side, entry, sl, tp, limit=False, min_rr=1.0):
    d = 1 if side == "BUY" else -1
    risk, reward = d * (entry - sl), d * (tp - entry)
    if risk <= 0 or reward < min_rr * risk:
        return None
    return {"side": side, "entry": entry, "sl": sl, "tp": tp, "limit": limit}

def find_setups(bars):
    """{strategy: {candle index: setup}}. Each setup uses only candles up to its index."""
    atr = atr14(bars)
    found = {k: {} for k in STRATEGIES}
    hi = lo = None              # latest confirmed, unbroken swing points (index, price)
    last_hi = last_lo = None    # latest confirmed swing points, broken or not
    trend = 0
    sweep_low = sweep_high = None   # index of the latest liquidity sweep
    crt = None                  # latest 1H CRT waiting for a 15m shift
    hours = {}                  # hour -> [high, low, close, candle count]
    day, rng, ny_done = None, None, False

    def add(name, i, s):
        if s:
            found[name][i] = s

    for i, (t, h, l, c) in enumerate(bars):
        # A swing is a high or low with two lower / higher candles on each side.
        j = i - 2
        if j >= 2:
            near = bars[j-2:j] + bars[j+1:i+1]
            if bars[j][1] > max(b[1] for b in near):
                hi = last_hi = (j, bars[j][1])
            if bars[j][2] < min(b[2] for b in near):
                lo = last_lo = (j, bars[j][2])
        if last_lo and l < last_lo[1] < c:
            sweep_low = i
        if last_hi and h > last_hi[1] > c:
            sweep_high = i

        # Market structure: a candle CLOSE through the latest swing.
        shift = 0
        for d, level in ((1, hi), (-1, lo)):
            if level and d * (c - level[1]) > 0:
                if trend == -d:
                    shift = d
                trend = d
                if d == 1:
                    hi = None
                else:
                    lo = None
                side = "BUY" if d == 1 else "SELL"
                origin = last_lo if d == 1 else last_hi

                # Fib: limit at 0.71 of the leg that broke structure; TP at 0, SL just past 1.
                if origin:
                    one = origin[1]
                    zero = max(b[1] for b in bars[origin[0]:i+1]) if d == 1 else min(b[2] for b in bars[origin[0]:i+1])
                    if abs(zero - one) >= 2 * atr[i]:
                        entry = zero - 0.71 * (zero - one)
                        s = setup(side, entry, one - d * 0.1 * atr[i], zero, limit=True)
                        if s and d * (c - entry) > 0:
                            s["fib"] = [zero, entry, one]
                            add("fib", i, s)

                # SMC: liquidity sweep, then a break that leaves a fair value gap.
                swept = sweep_low if d == 1 else sweep_high
                if swept is not None and i - swept <= 20:
                    for k in range(i, max(swept, 2) - 1, -1):
                        gap = (bars[k][2] - bars[k-2][1]) if d == 1 else (bars[k-2][2] - bars[k][1])
                        if gap > 0.1 * atr[i]:
                            entry = bars[k][2] if d == 1 else bars[k][1]
                            ext = min(b[2] for b in bars[swept:i+1]) if d == 1 else max(b[1] for b in bars[swept:i+1])
                            sl = ext - d * 0.1 * atr[i]
                            if d * (c - entry) > 0:
                                add("smc", i, setup(side, entry, sl, entry + 2 * (entry - sl), limit=True))
                            break

        if shift:
            side = "BUY" if shift == 1 else "SELL"
            stop = last_lo if shift == 1 else last_hi
            if stop:
                sl = stop[1] - shift * 0.1 * atr[i]
                add("mss", i, setup(side, c, sl, c + 2 * (c - sl)))

        # CRT on 1H: the candle sweeps one end of the previous range and closes back inside.
        hour = t // 3600
        x = hours.setdefault(hour, [h, l, c, 0])
        x[0], x[1], x[2], x[3] = max(x[0], h), min(x[1], l), c, x[3] + 1
        prev = hours.get(hour - 1)
        if t % 3600 == 2700 and x[3] == 4 and prev and prev[3] == 4:
            top, bottom = prev[0], prev[1]
            if x[1] < bottom < x[2] < top and x[0] <= top:
                crt = (i, 1, x[1], top)
                add("crt", i, setup("BUY", c, x[1] - 0.1 * atr[i], top))
            elif bottom < x[2] < top < x[0] and x[1] >= bottom:
                crt = (i, -1, x[0], bottom)
                add("crt", i, setup("SELL", c, x[0] + 0.1 * atr[i], bottom))

        # CRT+SMC: a 1H CRT confirmed by a 15m structure shift within 2 hours.
        if crt and i - crt[0] <= 8 and shift == crt[1]:
            _, d, extreme, target = crt
            add("crtsmc", i, setup("BUY" if d == 1 else "SELL", c, extreme - d * 0.1 * atr[i], target))
            crt = None

        # NY session: 08:00-11:00 New York sweeps the 03:00-08:00 range and closes back inside.
        local = datetime.fromtimestamp(t, NY)
        if local.date() != day:
            day, rng, ny_done = local.date(), None, False
        if 3 <= local.hour < 8:
            rng = [max(h, rng[0]), min(l, rng[1])] if rng else [h, l]
        elif 8 <= local.hour < 11 and rng and not ny_done:
            top, bottom = rng
            if l < bottom < c < top:
                s = setup("BUY", c, l - 0.1 * atr[i], top)
            elif h > top > c > bottom:
                s = setup("SELL", c, h + 0.1 * atr[i], bottom)
            else:
                s = None
            if s:
                add("ny", i, s)
                ny_done = True
    return found

def open_trade(s, bar):
    return dict(s, time=bar[0] + BAR, status="PENDING" if s["limit"] else "OPEN", age=0)

def step(t, bar):
    """Move a trade forward one candle. Returns the new status if it changed."""
    _, h, l, _ = bar
    buy = t["side"] == "BUY"
    before = t["status"]
    if before == "PENDING":
        t["age"] += 1
        if (l <= t["entry"]) if buy else (h >= t["entry"]):
            # filled; if the same candle also reaches the stop, count the loss
            t["status"] = "SL" if ((l <= t["sl"]) if buy else (h >= t["sl"])) else "OPEN"
        elif t["age"] >= WAIT or ((h >= t["tp"]) if buy else (l <= t["tp"])):
            t["status"] = "EXPIRED"
    elif (l <= t["sl"]) if buy else (h >= t["sl"]):
        t["status"] = "SL"
    elif (h >= t["tp"]) if buy else (l <= t["tp"]):
        t["status"] = "TP"
    return t["status"] if t["status"] != before else None

def backtest(bars, setups):
    wins = losses = 0
    net, t = 0.0, None
    for i, bar in enumerate(bars):
        if t:
            result = step(t, bar)
            if result == "TP":
                wins += 1
                net += abs(t["tp"] - t["entry"]) / abs(t["entry"] - t["sl"])
            elif result == "SL":
                losses += 1
                net -= 1
            if result in ("TP", "SL", "EXPIRED"):
                t = None
        if not t and i in setups:
            t = open_trade(setups[i], bar)
    total = wins + losses
    return {"trades": total, "winRate": round(100 * wins / total) if total else 0, "netR": round(net, 1)}

def notify(strategy, title, body):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("NTFY_TOPIC not set, no alert sent:", title)
        return
    req = urllib.request.Request(f"https://ntfy.sh/{topic}-{strategy}", data=body.encode(),
                                 headers={"Title": title, "Priority": "high"})
    try:
        urllib.request.urlopen(req, timeout=30).close()
    except Exception as e:
        print("Alert failed:", e)

def scan(name, bars, dp, state, now):
    found = find_setups(bars)
    last = state["last"].get(name, bars[-2][0])
    active = {s["strategy"]: s for s in state["signals"]
              if s["symbol"] == name and s["status"] in ("PENDING", "OPEN")}
    for i, bar in enumerate(bars):
        if bar[0] <= last:
            continue
        for key, label in STRATEGIES.items():
            t = active.get(key)
            if t:
                result = step(t, bar)
                if result:
                    word = {"OPEN": "entry filled", "TP": "TP hit", "SL": "SL hit",
                            "EXPIRED": "cancel limit order"}[result]
                    notify(key, f"{name} {word}", f"{label}: {t['side']} at {t['entry']}")
                    if result != "OPEN":
                        del active[key]
            if key not in active and i in found[key] and now - (bar[0] + BAR) <= FRESH:
                new = open_trade(found[key][i], bar)
                for k in ("entry", "sl", "tp"):
                    new[k] = round(new[k], dp)
                if "fib" in new:
                    new["fib"] = [round(v, dp) for v in new["fib"]]
                new.update(symbol=name, strategy=key)
                state["signals"].insert(0, new)
                active[key] = new
                kind = " LIMIT" if new["limit"] else ""
                notify(key, f"{new['side']}{kind} {name} ({label})",
                       f"Entry {new['entry']}\nTP {new['tp']}\nSL {new['sl']}")
    state["last"][name] = bars[-1][0]
    state["markets"][name] = {"price": round(bars[-1][3], dp), "updated": bars[-1][0] + BAR,
                              "backtest": {k: backtest(bars, found[k]) for k in STRATEGIES},
                              "analysis": analyse(bars, dp)}

def analyse(bars, dp):
    highs, lows = [], []
    for j in range(2, len(bars) - 2):
        near = bars[j-2:j] + bars[j+1:j+3]
        if bars[j][1] > max(b[1] for b in near):
            highs.append(bars[j][1])
        if bars[j][2] < min(b[2] for b in near):
            lows.append(bars[j][2])
    if len(highs) < 2 or len(lows) < 2:
        return "Not enough structure yet."
    up, down = highs[-1] > highs[-2], lows[-1] < lows[-2]
    bias = ("Bullish (higher high and higher low)" if up and not down else
            "Bearish (lower high and lower low)" if down and not up else "Ranging / mixed")
    return (f"15m structure: {bias}. Liquidity above {highs[-1]:.{dp}f}, "
            f"below {lows[-1]:.{dp}f}.")

def main():
    try:
        with open("signals.json") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    if state.get("v") != 2:    # start clean if the file is from the first version
        state = {"v": 2, "last": {}, "markets": {}, "signals": []}
    now, ok = time.time(), 0
    for name, (ticker, dp) in MARKETS.items():
        try:
            bars = fetch(ticker, now)
            if len(bars) < 250:
                raise ValueError(f"only {len(bars)} candles")
            scan(name, bars, dp, state, now)
            ok += 1
        except Exception as e:
            print(name, "failed:", e)
    if not ok:
        raise SystemExit("No market data received")
    state["signals"] = state["signals"][:300]
    state["scanned"] = int(now)
    with open("signals.json", "w") as f:
        json.dump(state, f, indent=1)
    print(f"Scanned {ok}/{len(MARKETS)} markets at {datetime.now(timezone.utc):%H:%M} UTC")

if __name__ == "__main__":
    main()

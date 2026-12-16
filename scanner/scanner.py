#!/usr/bin/env python3
"""
Stealth Accumulation Scanner v3: все крипто-перпетуалы Bybit, ранний сигнал до движения
Ищет раннее скрытое накопление: устойчивый taker-buy поток малыми сделками,
рост объёма при сдержанной цене, сжатие базы, относительную силу к BTC,
при этом штрафует уже разогнанные и перегретые фьючерсами монеты.

Источники (публичные, без ключей):
- Binance Vision spot: тикеры и дневные свечи (включая taker buy quote volume)
- CoinGecko: капитализация, FDV, ранг
- OKX: funding по SWAP для топ-кандидатов (если инструмент есть)
- Alternative.me: Fear & Greed

Это исследовательский скринер, не торговая рекомендация.
"""
import argparse
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.request
import subprocess
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
GOAL_DIR = os.path.dirname(BASE)
FILES_DIR = os.path.join(GOAL_DIR, "files")
LATEST_JSON = os.path.join(BASE, "latest.json")
JOURNAL = os.path.join(BASE, "signals.jsonl")
REPORT = os.path.join(FILES_DIR, "latest-report.md")

EXCLUDE = {
    "USDT","USDC","BUSD","DAI","TUSD","FDUSD","USDD","USDE","PYUSD","USD1",
    "RLUSD","BFUSD","U","USDS","USDF","USDX","GUSD","LUSD","SUSD","FRAX",
    "WBTC","WETH","WBNB","STETH","WSTETH","RETH","CBETH","BETH",
    "PAXG","XAUT",  # золото: другой класс актива, не альт с иксами
    "EUR","GBP","TRY","BRL","ARS","UAH","RUB","JPY","AUD",
}
FORCE = {"RUNE", "BTC", "ETH"}

def fetch_json(url, timeout=20, retries=2):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 stealth-scanner/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(0.6 * (i + 1))
    try:
        out = subprocess.check_output(["curl", "-s", "--max-time", str(timeout), url], timeout=timeout + 5)
        return json.loads(out.decode("utf-8"))
    except Exception:
        raise last

def clamp(x, lo, hi):
    return max(lo, min(hi, x))

def pct(a, b):
    return (a / b - 1.0) * 100.0 if b else 0.0

def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0

def stdev(xs):
    return statistics.pstdev(xs) if len(xs) > 1 else 0.0

def score_between(x, lo, hi, points):
    """Линейно: lo -> 0, hi -> points (hi может быть меньше lo для обратных метрик)."""
    if hi == lo:
        return points / 2
    t = (x - lo) / (hi - lo)
    return clamp(t, 0, 1) * points

# Ручные соответствия: имя контракта Bybit -> тикер спота на других биржах
SPOT_ALIAS = {
    "RAYDIUM": "RAY", "SHIB1000": "SHIB", "PUMPFUN": "PUMP",
    "LUNA2": "LUNA", "SKYAI1": "SKYAI",
}

def norm_base(base):
    """1000PEPE -> PEPE и т.п.: множитель контракта Bybit, на споте монета одна."""
    if base in SPOT_ALIAS:
        return SPOT_ALIAS[base]
    return re.sub(r"^(1000000|10000|1000)", "", base)

def get_bybit_futures():
    """Все крипто-перпетуалы Bybit USDT. Акции, ETF, сырьё, индексы и форекс
    отсекаются по rwa_id: у них coin_id пуст, а rwa_id заполнен.
    Прямой API Bybit с этого сервера отдаёт 403, поэтому список берётся
    из публичного каталога CoinGecko derivatives (обновляется каждый скан)."""
    d = fetch_json("https://api.coingecko.com/api/v3/derivatives/exchanges/bybit?include_tickers=all", timeout=30)
    rows, excluded_rwa = [], 0
    for t in (d.get("tickers", []) if isinstance(d, dict) else []):
        if not isinstance(t, dict):
            continue
        if t.get("contract_type") != "perpetual" or t.get("target") != "USDT":
            continue
        if t.get("rwa_id") or not t.get("coin_id"):
            excluded_rwa += 1
            continue
        base = (t.get("base") or "").upper()
        if not base or base in EXCLUDE:
            continue
        try:
            price = float((t.get("converted_last") or {}).get("usd") or t.get("last") or 0)
            fut_vol = float((t.get("converted_volume") or {}).get("usd") or 0)
        except Exception:
            continue
        if price <= 0:
            continue
        rows.append({
            "base": base, "spot_base": norm_base(base), "coin_id": t["coin_id"],
            "bybit_symbol": t.get("symbol"), "price": price, "bybit_price": price,
            "change_24h": t.get("h24_percentage_change") or 0.0,
            "futures_volume_24h": fut_vol,
            "open_interest_usd": t.get("open_interest_usd"),
            # CoinGecko отдаёт funding в процентах: -0.012 = -0.012%/8ч
            "funding_bybit": (t["funding_rate"] / 100.0) if t.get("funding_rate") is not None else None,
            "spread_pct": (t["bid_ask_spread"] * 100.0) if t.get("bid_ask_spread") is not None else None,
        })
    return rows, excluded_rwa

def get_spot_venues():
    """Спот-тикеры площадок для свечей и потока: Binance даёт taker-buy,
    остальные закрывают монеты, которых нет на Binance spot."""
    venues = {}
    try:
        venues["binance"] = {}
        for t in fetch_json("https://data-api.binance.vision/api/v3/ticker/24hr"):
            if t["symbol"].endswith("USDT"):
                venues["binance"][t["symbol"][:-4]] = float(t.get("quoteVolume") or 0.0)
    except Exception as e:
        print(f"WARN binance tickers: {e}", file=sys.stderr)
    try:
        venues["mexc"] = {}
        for t in fetch_json("https://api.mexc.com/api/v3/ticker/24hr"):
            if t["symbol"].endswith("USDT"):
                venues["mexc"][t["symbol"][:-4]] = float(t["quoteVolume"])
    except Exception as e:
        print(f"WARN mexc tickers: {e}", file=sys.stderr)
    try:
        venues["gate"] = {}
        for t in fetch_json("https://api.gateio.ws/api/v4/spot/tickers"):
            if t["currency_pair"].endswith("_USDT"):
                venues["gate"][t["currency_pair"][:-5]] = float(t["quote_volume"])
    except Exception as e:
        print(f"WARN gate tickers: {e}", file=sys.stderr)
    try:
        venues["bitget"] = {}
        for t in fetch_json("https://api.bitget.com/api/v2/spot/market/tickers").get("data", []):
            if t["symbol"].endswith("USDT"):
                venues["bitget"][t["symbol"][:-4]] = float(t["quoteVolume"])
    except Exception as e:
        print(f"WARN bitget tickers: {e}", file=sys.stderr)
    try:
        venues["okx"] = {}
        for t in fetch_json("https://www.okx.com/api/v5/market/tickers?instType=SPOT").get("data", []):
            if t["instId"].endswith("-USDT"):
                venues["okx"][t["instId"][:-5]] = float(t["volCcy24h"]) * float(t["last"])
    except Exception as e:
        print(f"WARN okx tickers: {e}", file=sys.stderr)
    return venues

def get_universe(limit=1000):
    bybit, excluded_rwa = get_bybit_futures()
    venues = get_spot_venues()
    # CoinGecko top-5000 по coin_id (не по символу: нет коллизий тикеров)
    cg = {}
    try:
        def cg_page(page):
            return page, fetch_json(f"https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250&page={page}&sparkline=false")
        with ThreadPoolExecutor(max_workers=5) as ex:
            pages = dict(ex.map(cg_page, range(1, 21)))
        for page in sorted(pages):
            if not isinstance(pages[page], list):
                continue
            for c in pages[page]:
                if isinstance(c, dict) and c.get("id") and c["id"] not in cg:
                    cg[c["id"]] = c
    except Exception as e:
        print(f"WARN CoinGecko markets: {e}", file=sys.stderr)

    rows = []
    for r in bybit:
        c = cg.get(r["coin_id"]) or {}
        r["name"] = c.get("name") or r["base"]
        r["market_cap"] = c.get("market_cap")
        r["fdv"] = c.get("fully_diluted_valuation")
        r["rank"] = c.get("market_cap_rank")
        # Выбор спот-площадки: Binance в приоритете (есть taker-buy),
        # иначе площадка с максимальным спот-объёмом.
        sb = r["spot_base"]
        if sb in venues.get("binance", {}):
            r["venue"] = "binance"
            r["quote_volume_24h"] = venues["binance"][sb]
        else:
            best = None
            for name in ("mexc", "gate", "bitget", "okx"):
                vol = venues.get(name, {}).get(sb)
                if vol is not None and (best is None or vol > best[1]):
                    best = (name, vol)
            if best:
                r["venue"], r["quote_volume_24h"] = best
            else:
                r["venue"] = None
                r["quote_volume_24h"] = 0.0
        r["symbol"] = sb + "USDT"
        r["excluded_rwa"] = excluded_rwa
        rows.append(r)
    rows.sort(key=lambda x: x["futures_volume_24h"], reverse=True)
    return rows[:limit]

def _proxy_taker(open_, high, low, close, quote_volume):
    """Площадки без taker-данных: оцениваем долю агрессивных покупок по
    положению закрытия в диапазоне свечи (CLV). Это прокси, не точный поток."""
    if high <= low:
        ratio = 0.55 if close > open_ else 0.45
    else:
        clv = ((close - low) - (high - close)) / (high - low)  # -1..1
        ratio = clamp(0.5 + 0.18 * clv, 0.30, 0.70)
    return quote_volume * ratio

def get_klines(row, interval="1d", limit=120):
    """Дневные (или 4ч) свечи с площадки монеты. Binance даёт точный taker-buy,
    остальные — прокси по CLV, что помечается в row['flow_proxy']."""
    venue = row.get("venue")
    sb = row["spot_base"]
    out = []
    if venue == "binance":
        raw = fetch_json(f"https://data-api.binance.vision/api/v3/klines?symbol={sb}USDT&interval={interval}&limit={limit}")
        for k in raw:
            out.append({"ts": int(k[0]), "open": float(k[1]), "high": float(k[2]),
                        "low": float(k[3]), "close": float(k[4]), "volume": float(k[5]),
                        "quote_volume": float(k[7]), "trades": int(k[8]),
                        "taker_buy_quote": float(k[10])})
    elif venue == "mexc":
        raw = fetch_json(f"https://api.mexc.com/api/v3/klines?symbol={sb}USDT&interval={interval}&limit={limit}")
        for k in raw:
            o,h,l,c,qv = float(k[1]),float(k[2]),float(k[3]),float(k[4]),float(k[7])
            out.append({"ts": int(k[0]), "open": o, "high": h, "low": l, "close": c,
                        "volume": float(k[5]), "quote_volume": qv, "trades": 0,
                        "taker_buy_quote": _proxy_taker(o,h,l,c,qv)})
    elif venue == "gate":
        iv = "1d" if interval == "1d" else "4h"
        raw = fetch_json(f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={sb}_USDT&interval={iv}&limit={limit}")
        for k in raw:  # ts, quote_vol, close, high, low, open, base_vol, closed
            qv,c,h,l,o = float(k[1]),float(k[2]),float(k[3]),float(k[4]),float(k[5])
            out.append({"ts": int(k[0])*1000, "open": o, "high": h, "low": l, "close": c,
                        "volume": float(k[6]), "quote_volume": qv, "trades": 0,
                        "taker_buy_quote": _proxy_taker(o,h,l,c,qv)})
    elif venue == "bitget":
        gran = "1day" if interval == "1d" else "4h"
        raw = fetch_json(f"https://api.bitget.com/api/v2/spot/market/candles?symbol={sb}USDT&granularity={gran}&limit={limit}").get("data", [])
        for k in raw:  # ts o h l c baseVol quoteVol usdtVol
            o,h,l,c,qv = float(k[1]),float(k[2]),float(k[3]),float(k[4]),float(k[6])
            out.append({"ts": int(k[0]), "open": o, "high": h, "low": l, "close": c,
                        "volume": float(k[5]), "quote_volume": qv, "trades": 0,
                        "taker_buy_quote": _proxy_taker(o,h,l,c,qv)})
    elif venue == "okx":
        bar = "1D" if interval == "1d" else "4H"
        raw = fetch_json(f"https://www.okx.com/api/v5/market/candles?instId={sb}-USDT&bar={bar}&limit={min(limit,100)}").get("data", [])
        for k in reversed(raw):  # OKX отдаёт от новых к старым
            o,h,l,c,qv = float(k[1]),float(k[2]),float(k[3]),float(k[4]),float(k[7])
            out.append({"ts": int(k[0]), "open": o, "high": h, "low": l, "close": c,
                        "volume": float(k[5]), "quote_volume": qv, "trades": 0,
                        "taker_buy_quote": _proxy_taker(o,h,l,c,qv)})
    else:
        return []
    # Масштаб цены контракта с множителем (1000PEPE) не важен для процентов,
    # но отчётную цену берём из Bybit.
    return out

def metrics(row, klines, btc_ret):
    # Последняя свеча ещё формируется: для устойчивости берём закрытые дни,
    # но цену/объём 24ч показываем текущие из тикера.
    k = klines[:-1] if len(klines) > 40 else klines
    if len(k) < 21:
        return None  # совсем новая монета: истории мало даже для базы
    closes = [x["close"] for x in k]
    price = row["price"]
    if not row.get("quote_volume_24h"):
        row["quote_volume_24h"] = klines[-1]["quote_volume"] if klines else 0.0
    def ret(days):
        return pct(closes[-1], closes[-1-days]) if len(closes) > days else 0.0
    r7, r14, r30, r60, r90 = ret(7), ret(14), ret(30), ret(60), ret(min(90, len(closes)-1))
    def window(n, offset=0):
        end = max(0, len(k) - offset)
        return k[max(0, end-n):end]
    def taker_ratio(days, offset=0):
        w = window(days, offset)
        qv = sum(x["quote_volume"] for x in w)
        tb = sum(x["taker_buy_quote"] for x in w)
        return tb / qv if qv else 0.5
    def avg_qv(days, offset=0):
        return mean([x["quote_volume"] for x in window(days, offset)])
    def cvd_ratio(days):
        w = window(days)
        qv = sum(x["quote_volume"] for x in w)
        delta = sum(2*x["taker_buy_quote"] - x["quote_volume"] for x in w)
        return delta / qv if qv else 0.0
    tr7, tr14, tr30 = taker_ratio(7), taker_ratio(14), taker_ratio(30)
    tr_prev14 = taker_ratio(14, 14)
    vol_ratio = avg_qv(7) / avg_qv(30, 7) if avg_qv(30, 7) else 1.0
    vol_ratio14 = avg_qv(14) / avg_qv(30, 14) if avg_qv(30, 14) else 1.0
    # Устойчивость малых покупок: доля дней, где покупатели-тейкеры доминировали
    persist14 = mean([1.0 if x["quote_volume"] and x["taker_buy_quote"]/x["quote_volume"] > 0.52 else 0.0
                      for x in window(14)])
    # Средний чек сделки: падение чека при росте объёма = след TWAP/нарезки, а не одного кита
    def avg_trade(days, offset=0):
        w = window(days, offset)
        tr = sum(x["trades"] for x in w)
        return sum(x["quote_volume"] for x in w) / tr if tr else 0.0
    trade_size_ratio = avg_trade(14) / avg_trade(30, 14) if avg_trade(30, 14) else 1.0
    _tr_prev = mean([x["trades"] for x in window(30, 14)])
    trades_ratio = (mean([x["trades"] for x in window(14)]) / _tr_prev) if _tr_prev else 1.0
    # Сжатие волатильности и база
    logrets = [math.log(closes[i]/closes[i-1]) for i in range(1, len(closes)) if closes[i-1] > 0]
    vol14 = stdev(logrets[-14:]) * 100
    vol60 = stdev(logrets[-60:]) * 100 if len(logrets) >= 60 else stdev(logrets) * 100
    compression = vol14 / vol60 if vol60 else 1.0
    high30 = max(x["high"] for x in window(30)); low30 = min(x["low"] for x in window(30))
    high90 = max(x["high"] for x in k[-90:]); low90 = min(x["low"] for x in k[-90:])
    pos30 = (closes[-1] - low30) / (high30 - low30) if high30 > low30 else 0.5
    drawdown90 = pct(closes[-1], high90)
    # Close location: закрываются ли дни у верхов диапазона (покупатель держит цену)
    clv = []
    for x in window(14):
        rng = x["high"] - x["low"]
        clv.append(((x["close"]-x["low"]) - (x["high"]-x["close"])) / rng if rng else 0.0)
    clv14 = mean(clv)
    # Higher lows: минимум второй половины базы выше первой
    lows14 = [x["low"] for x in window(14)]
    higher_low = min(lows14[7:]) / min(lows14[:7]) - 1.0 if min(lows14[:7]) else 0.0
    # --- Структура рынка v6: ATR, тренд, свинг-уровни, объёмный профиль ---
    trs = []
    for i in range(1, len(k)):
        trs.append(max(k[i]["high"]-k[i]["low"], abs(k[i]["high"]-k[i-1]["close"]), abs(k[i]["low"]-k[i-1]["close"])))
    atr14 = mean(trs[-14:]) if trs else 0.0
    atr14_pct = atr14 / closes[-1] * 100 if closes[-1] else 0.0
    def ema(vals, n):
        if not vals: return 0.0
        a = 2/(n+1); v = vals[0]
        for x in vals[1:]: v = a*x + (1-a)*v
        return v
    ema20, ema50 = ema(closes[-60:], 20), ema(closes[-90:], 50)
    trend = "up" if closes[-1] > ema20 > ema50 else "down" if closes[-1] < ema20 < ema50 else "range"
    # Свинг-уровни: фракталы 2 слева/справа за 90 дней, кластеры в пределах 0.7 ATR
    def swing_levels(kind):
        pts = []
        w = k[-90:]
        for i in range(2, len(w)-2):
            v = w[i]["low"] if kind == "low" else w[i]["high"]
            neigh = [w[j]["low" if kind=="low" else "high"] for j in (i-2,i-1,i+1,i+2)]
            if (kind=="low" and v <= min(neigh)) or (kind=="high" and v >= max(neigh)):
                pts.append(v)
        clusters = []
        for v in sorted(pts):
            if clusters and abs(v-clusters[-1][0]) <= max(0.35*atr14, v*0.005):
                c = clusters[-1]; c[0] = (c[0]*c[1]+v)/(c[1]+1); c[1] += 1
            else:
                clusters.append([v,1])
        return clusters
    sup_clusters = [c for c in swing_levels("low") if c[0] < closes[-1]*0.995]
    res_clusters = [c for c in swing_levels("high") if c[0] > closes[-1]*1.005]
    support = max(sup_clusters, key=lambda c:(c[1], c[0]))[0] if sup_clusters else low30
    support_touches = max((c[1] for c in sup_clusters if abs(c[0]-support)<1e-12), default=1)
    resistance = min(res_clusters, key=lambda c:c[0])[0] if res_clusters else high30
    resistance_touches = max((c[1] for c in res_clusters if abs(c[0]-resistance)<1e-12), default=1)
    # POC: ценовой бин с максимальным объёмом за 60 дней (дневные свечи, приближение)
    poc = closes[-1]
    w60 = k[-30:]
    lo60, hi60 = min(x["low"] for x in w60), max(x["high"] for x in w60)
    if hi60 > lo60:
        bins = [0.0]*24
        for x in w60:
            idx = min(23, max(0, int((x["close"]-lo60)/(hi60-lo60)*24)))
            bins[idx] += x["quote_volume"]
        poc = lo60 + (bins.index(max(bins))+0.5)/24*(hi60-lo60)
    excess14 = r14 - btc_ret.get(14, 0.0)
    excess30 = r30 - btc_ret.get(30, 0.0)

    # --- Scoring 0..100 ---
    reasons, warnings = [], []
    # 1) Скрытый поток покупок: 30
    s_flow = (score_between(tr14, 0.495, 0.545, 11) +
              score_between(tr14 - tr_prev14, -0.01, 0.025, 6) +
              score_between(cvd_ratio(14), -0.02, 0.09, 7) +
              score_between(persist14, 0.35, 0.75, 6))
    if tr14 >= 0.525: reasons.append(f"taker-buy 14д {tr14*100:.1f}% — покупатели устойчиво агрессивнее продавцов")
    if persist14 >= 0.6: reasons.append(f"покупки не одним днём: {persist14*100:.0f}% дней с доминированием покупателей")
    if trade_size_ratio < 0.85 and trades_ratio > 1.15:
        reasons.append("объём растёт числом сделок при меньшем среднем чеке — похоже на нарезку/TWAP")
    # 2) Абсорбция и база: 20
    absorption = vol_ratio14 / (1.0 + abs(r14) / 12.0)
    s_base = (score_between(vol_ratio14, 0.7, 1.8, 6) +
              score_between(absorption, 0.6, 1.5, 5) +
              score_between(compression, 1.25, 0.65, 4) +
              score_between(clv14, -0.15, 0.35, 3) +
              score_between(higher_low, -0.04, 0.04, 2))
    if vol_ratio14 >= 1.25 and abs(r14) <= 12:
        reasons.append(f"объём 14д x{vol_ratio14:.2f} при цене {r14:+.1f}% — абсорбция предложения")
    if compression <= 0.8:
        reasons.append(f"волатильность сжалась (x{compression:.2f} к 60д) — база перед движением")
    if higher_low > 0.015:
        reasons.append("минимумы базы повышаются")
    # 3) Относительная сила к BTC: 15 (не даём плоской монете максимум только за падение BTC)
    s_rs = (score_between(excess14, -8, 14, 6) + score_between(r14, -18, 8, 3) +
            score_between(excess30, -15, 20, 4) + score_between(r30, -35, 10, 2))
    if excess14 >= 6: reasons.append(f"сильнее BTC на {excess14:+.1f} п.п. за 14д")
    # 4) Ликвидность и качество токеномики: 15
    qv = row["quote_volume_24h"]
    s_liq = score_between(math.log10(max(qv, 1)), 5.6, 8.3, 8)
    mcap, fdv = row.get("market_cap"), row.get("fdv")
    fdv_ratio = (fdv / mcap) if mcap and fdv else None
    if fdv_ratio is None:
        s_liq += 3.5
    else:
        s_liq += score_between(fdv_ratio, 3.0, 1.05, 7)
        if fdv_ratio > 2.2: warnings.append(f"FDV/mcap x{fdv_ratio:.1f} — риск будущего предложения/разлоков")
    # 5) Тайминг: ещё не разогнана и не падающий нож: 20
    if -6 <= r7 <= 10:
        s_time_ext = 8.0
    elif r7 > 10:
        s_time_ext = clamp(8 - (r7 - 10) * 0.35, 0, 8)
    else:
        s_time_ext = clamp(8 - (-6 - r7) * 0.45, 0, 8)
    s_time = (s_time_ext +
              score_between(pos30, 0.12, 0.72, 5) +
              score_between(drawdown90, -75, -28, 4) +
              score_between(r30, -35, 8, 3))
    if r7 > 22: warnings.append(f"уже +{r7:.0f}% за 7д — поздно для скрытого накопления, риск погони")
    if r30 < -32: warnings.append(f"{r30:.0f}% за 30д — падающий нож, нужна отдельная проверка причин")
    if pos30 > 0.88: warnings.append("цена у верха 30д диапазона — вход хуже, чем в базе")

    total = s_flow + s_base + s_rs + s_liq + s_time
    # Анти-шум: событийный взрыв объёма/цены — это не тихое накопление
    if vol_ratio14 > 4:
        total -= 8; warnings.append(f"объём x{vol_ratio14:.1f} — событийный взрыв, а не тихая нарезка")
    if abs(r7) > 25:
        total -= 6; warnings.append(f"движение {r7:+.0f}% за 7д — режим пампа/дампа, сигнал накопления недостоверен")
    if compression > 1.6:
        total -= 4; warnings.append("волатильность резко расширилась — базы нет")
    # Дивергенция потока и цены: агрессивные покупки не двигают цену вверх —
    # крупный продавец раздаёт в биды либо объём накручен (wash trading)
    if tr14 > 0.55 and r14 < -5:
        total -= 6; warnings.append("taker-buy экстремальный, а цена падает — возможна раздача в покупки или wash trading, нужна проверка других бирж")
    # Жёсткие потолки: уже разогнанная монета не может быть «скрытым накоплением»
    if r7 > 25:
        total = min(total, 55)
    if vol_ratio14 > 4:
        total = min(total, 58)

    # --- Тиры и отдельная оценка слабых монет ---
    # Слабые монеты пампят первыми: тонкий стакан, малый флоат, легко сдвинуть цену.
    # Но там же больше всего манипуляций, поэтому тир C ранжируется отдельно
    # и с анти-манипуляционными штрафами, а не смешивается с ликвидными.
    rank = row.get("rank") or 9999
    if (mcap and mcap >= 300_000_000) or qv >= 2_000_000:
        tier = "A"
    elif (mcap and mcap >= 50_000_000) or qv >= 500_000:
        tier = "B"
    else:
        tier = "C"
    vol_mcap = (qv / mcap) if mcap else None
    # Сладкая зона пампа: капитализация достаточно мала, чтобы сдвинуть,
    # но не микроскопическая, где выход невозможен.
    if mcap is None:
        sweet = 3.0
    elif mcap < 2_000_000:
        sweet = 2.0; warnings.append(f"mcap {fmt_money(mcap)} — микро-кап, выход может быть невозможен")
    elif mcap < 5_000_000:
        sweet = 6.0
    elif mcap <= 80_000_000:
        sweet = 10.0
    elif mcap <= 300_000_000:
        sweet = 7.0
    else:
        sweet = 4.0
    turnover_pts = score_between(vol_mcap or 0, 0.005, 0.15, 5)
    if vol_mcap and vol_mcap > 0.6:
        turnover_pts = 1.0
        warnings.append(f"оборот {vol_mcap:.1f}x mcap за сутки — churn/накрутка, а не накопление")
    weak_liq = sweet + turnover_pts
    spread = row.get("spread_pct")
    spread_penalty = 0.0
    if spread is not None:
        if spread > 1.5:
            spread_penalty = 10.0; warnings.append(f"спред {spread:.2f}% — стакан пустой, цена легко манипулируется")
        elif spread > 0.5:
            spread_penalty = 5.0; warnings.append(f"спред {spread:.2f}% — тонкий стакан")
        elif spread > 0.25:
            spread_penalty = 2.0
    score_weak = clamp(total - s_liq + weak_liq - spread_penalty, 0, 100)
    if spread is not None and spread > 1.5:
        score_weak = min(score_weak, 55)
    if r7 > 25:
        score_weak = min(score_weak, 55)
    elif r7 > 15:
        score_weak = min(score_weak, 60)  # уже пошла: не ранний сигнал
    if r14 > 30:
        score_weak = min(score_weak, 58)

    # --- Фьючерсный контекст Bybit: фандинг, OI, деривативный перекос ---
    funding = row.get("funding_bybit")
    oi = row.get("open_interest_usd")
    oi_mcap = (oi / mcap) if oi and mcap else None
    fut_spot = (row["futures_volume_24h"] / qv) if qv else None
    if funding is not None:
        if funding > 0.0005:
            total -= 4; score_weak -= 4
            warnings.append(f"funding Bybit {funding*100:.3f}%/8ч — лонги перегреты")
        elif funding > 0.00025:
            total -= 2; score_weak -= 2
            warnings.append(f"funding Bybit {funding*100:.3f}%/8ч — толпа уже в лонгах")
        elif funding < -0.0001:
            total += 2; score_weak += 2
            reasons.append(f"funding Bybit {funding*100:.3f}%/8ч — шорты платят, есть топливо squeeze")
    if oi_mcap and oi_mcap > 1.0:
        total -= 6; score_weak -= 6
        warnings.append(f"OI {oi_mcap:.1f}x mcap — деривативная толпа огромна, риск каскада")
    elif oi_mcap and oi_mcap > 0.5:
        total -= 3; score_weak -= 3
        warnings.append(f"OI {oi_mcap:.2f}x mcap — позиция толпы уже большая")
    if fut_spot and fut_spot > 25:
        warnings.append(f"фьючерсный объём x{fut_spot:.0f} от спота — движение деривативное, спот не подтверждает")

    # --- Ранний сигнал: поймать ДО движения, а не после ---
    # Цена ещё не ушла, база сжата, объём только просыпается, поток уже есть,
    # капитализация мала, толпа в фьючерсах ещё не набилась.
    flow_proxy = row.get("venue") != "binance"
    if flow_proxy:
        warnings.append(f"поток оценён прокси по свечам {row.get('venue')}, точного taker-buy нет")
    e = 0.0
    # ещё не выросла (25)
    e += 10 if -8 <= r7 <= 8 else clamp(10 - (abs(r7) - 8) * 0.7, 0, 10)
    e += 8 if -15 <= r14 <= 15 else clamp(8 - (abs(r14) - 15) * 0.35, 0, 8)
    e += score_between(pos30, 0.15, 0.65, 7) if pos30 <= 0.85 else clamp(7 - (pos30 - 0.85) * 30, 0, 7)
    # сжатие и база (20)
    e += score_between(compression, 1.2, 0.6, 10)
    e += score_between(clv14, -0.15, 0.35, 5)
    e += 5 if higher_low > 0.01 else (2.5 if higher_low > -0.02 else 0)
    # поток покупок уже есть (25)
    e += score_between(tr14, 0.495, 0.545, 12)
    e += score_between(persist14, 0.35, 0.75, 8)
    e += score_between(cvd_ratio(14), -0.02, 0.09, 5)
    # объём просыпается, но не взорвался (15)
    if 1.05 <= vol_ratio14 <= 2.5:
        e += 15
    elif vol_ratio14 < 1.05:
        e += score_between(vol_ratio14, 0.5, 1.05, 10)
    else:
        e += clamp(15 - (vol_ratio14 - 2.5) * 6, 0, 15)
    # потенциал движения: малая капа, низкий FDV, умеренная сила к BTC (15)
    e += sweet  # 0..10 из слабого тира
    e += score_between(excess14, -5, 12, 5) if excess14 <= 25 else 1
    if flow_proxy:
        e -= 5
    if funding is not None and funding > 0.0005:
        e -= 6
    if oi_mcap and oi_mcap > 0.5:
        e -= 6
    # Жёсткие потолки раннего сигнала: уже выросшая монета — не ранняя
    if r7 > 15:
        e = min(e, 50)
    if r7 > 25 or r14 > 40:
        e = min(e, 40)
    if (row.get("change_24h") or 0) > 20:
        e = min(e, 55)
    if pos30 > 0.92:
        e = min(e, 55)
    if r90 > 30 and tr14 < 0.52:
        e -= 5; warnings.append(f"длинный рост 90д {r90:+.0f}% без подтверждения потока — истощение, а не ранний этап")
    elif r90 > 30:
        reasons.append(f"длинный рост 90д {r90:+.0f}% с потоком покупок — тренд может продолжаться, вход только на откате")
    if r60 > 20 and tr14 < 0.52:
        e -= 3; warnings.append(f"рост 60д {r60:+.0f}% без потока — риск отката")
    if tr7 < tr14 - 0.03 and r7 > 5:
        e -= 4; warnings.append("поток покупок иссякает на росте — ранний признак отката до цены")
    elif tr7 > tr14 + 0.02 and r7 > 0:
        reasons.append("поток покупок усиливается на росте — тренд подтверждён")
    # Откат или разворот: условия заданы до движения, не задним числом
    if tr14 >= 0.52 and higher_low > -0.02 and pos30 > 0.15:
        reasons.append("структура отката: база цела, поток держится — докупка только траншами по уровням")
    elif tr14 < 0.50 and r14 < 0:
        warnings.append("структура разворота: поток ниже 50% и цена падает — усреднение запрещено до новой базы")
    # --- v7 уникальные индексы: скрытый покупатель и ловушка ---
    twap_pts = 15 if (trade_size_ratio < 0.85 and trades_ratio > 1.15) else 8 if (trade_size_ratio < 0.95 and trades_ratio > 1.05) else 0
    hidden_buyer = clamp(
        score_between(tr14, 0.495, 0.545, 25) +
        score_between(persist14, 0.35, 0.75, 20) +
        score_between(absorption, 0.6, 1.5, 20) +
        twap_pts +
        score_between(clv14, -0.15, 0.35, 10) +
        (10 if higher_low > 0.01 else 5 if higher_low > -0.02 else 0), 0, 100)
    trap = 0.0
    if tr14 > 0.55 and r14 < -5: trap += 30  # раздача в покупки / wash
    if vol_ratio14 > 4: trap += 20            # событийный взрыв
    if fdv_ratio and fdv_ratio > 2.2: trap += 15
    if qv < 100000: trap += 15                # тонкий выход
    if spread is not None and spread > 0.5: trap += 10
    if funding is not None and funding > 0.0005: trap += 10
    if oi_mcap and oi_mcap > 0.5: trap += 10
    if flow_proxy: trap += 10                 # нет точного потока
    if r7 > 15: trap += 15                    # уже пошла
    trap_index = clamp(trap, 0, 100)
    score_early = clamp(e, 0, 100)
    total = clamp(total, 0, 100)
    score_weak = clamp(score_weak, 0, 100)
    return {
        **row,
        "ret_7d": r7, "ret_14d": r14, "ret_30d": r30, "ret_60d": r60, "ret_90d": r90,
        "excess_14d_vs_btc": excess14, "excess_30d_vs_btc": excess30,
        "taker_buy_7d": tr7, "taker_buy_14d": tr14, "taker_buy_30d": tr30,
        "taker_buy_delta": tr14 - tr_prev14, "cvd_ratio_14d": cvd_ratio(14),
        "cvd_divergence": ("bullish" if r14 < 0 and cvd_ratio(14) > 0.02 else
                           "bearish" if r14 > 0 and cvd_ratio(14) < -0.02 else "none"),
        "persist_14d": persist14, "vol_ratio_14d": vol_ratio14,
        "trade_size_ratio": trade_size_ratio, "trades_ratio": trades_ratio,
        "compression": compression, "pos_30d": pos30, "drawdown_90d": drawdown90,
        "clv_14d": clv14, "higher_low": higher_low, "fdv_ratio": fdv_ratio,
        "high_30d": high30, "low_30d": low30,
        "atr14": atr14, "atr14_pct": round(atr14_pct,2),
        "ema20": ema20, "ema50": ema50, "trend": trend,
        "support": support, "support_touches": support_touches,
        "resistance": resistance, "resistance_touches": resistance_touches,
        "poc_60d": poc, "hidden_buyer": round(hidden_buyer,1), "trap_index": round(trap_index,1), "high_90d": high90, "low_90d": low90,
        "score_parts": {"flow": round(s_flow,1), "base": round(s_base,1),
                        "rs": round(s_rs,1), "liquidity": round(s_liq,1),
                        "timing": round(s_time,1)},
        "score": round(total, 1), "reasons": reasons, "warnings": warnings,
        "tier": tier, "score_weak": round(score_weak, 1),
        "score_early": round(score_early, 1), "flow_proxy": flow_proxy,
        "oi_mcap": oi_mcap, "fut_spot_ratio": fut_spot, "history_days": len(k),
        "vol_mcap": vol_mcap,
        "funding_okx": None,
    }

def add_funding(rows, top_n=45):
    def one(r):
        inst = f"{r['base']}-USDT-SWAP"
        try:
            d = fetch_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst}", timeout=10, retries=0)
            if d.get("code") == "0" and d.get("data"):
                return r["base"], float(d["data"][0]["fundingRate"])
        except Exception:
            pass
        return r["base"], None
    targets = rows[:top_n] + [r for r in rows if r["base"] in FORCE and r not in rows[:top_n]]
    with ThreadPoolExecutor(max_workers=8) as ex:
        for base, funding in ex.map(one, targets):
            for r in rows:
                if r["base"] == base:
                    r["funding_okx"] = funding
    # Штраф/бонус за перегрев деривативов: максимум +-4 балла, пересчёт итога
    for r in rows:
        f = r.get("funding_okx")
        if f is None:
            continue
        adj = 0.0
        if f > 0.0005:
            adj = -4.0; r["warnings"].append(f"funding OKX {f*100:.3f}%/8ч — лонги перегреты")
        elif f > 0.00025:
            adj = -2.0; r["warnings"].append(f"funding OKX {f*100:.3f}%/8ч — толпа уже в лонгах")
        elif f < -0.0001:
            adj = 2.0; r["reasons"].append(f"funding OKX {f*100:.3f}%/8ч — шорты платят, есть топливо squeeze")
        r["score"] = round(clamp(r["score"] + adj, 0, 100), 1)
        r["funding_adj"] = adj
    rows.sort(key=lambda x: x["score"], reverse=True)
    return rows

def classify(score):
    if score >= 75: return "СИЛЬНОЕ скрытое накопление"
    if score >= 66: return "раннее накопление / watchlist"
    if score >= 57: return "слабый сигнал"
    return "нет сигнала"

def fmt_price(p):
    if p >= 100: return f"${p:,.2f}"
    if p >= 1: return f"${p:.3f}"
    return f"${p:.5f}"

def fmt_money(x):
    if not x: return "—"
    if x >= 1e9: return f"${x/1e9:.2f}B"
    if x >= 1e6: return f"${x/1e6:.1f}M"
    return f"${x/1e3:.0f}K"

def get_dex_pools(pages=5):
    """DEX-слой: трендовые пулы GeckoTerminal. Слабые DEX-токены пампят раньше CEX,
    но там максимум скама, поэтому это отдельный высокорисковый watchlist."""
    pools = []
    seen = set()
    for page in range(1, pages + 1):
        try:
            d = fetch_json(f"https://api.geckoterminal.com/api/v2/networks/trending_pools?page={page}&include=base_token,dex,network", timeout=20)
        except Exception as e:
            print(f"WARN GeckoTerminal page {page}: {e}", file=sys.stderr)
            continue
        included = {x["id"]: x for x in d.get("included", [])}
        for pool in d.get("data", []):
            a = pool.get("attributes", {})
            rel = pool.get("relationships", {})
            base_id = (rel.get("base_token", {}).get("data") or {}).get("id")
            token = included.get(base_id, {}).get("attributes", {})
            symbol = (token.get("symbol") or "?").upper()
            network = (rel.get("network", {}).get("data") or {}).get("id", "?")
            key = (network, token.get("address") or pool["id"])
            if key in seen:
                continue
            seen.add(key)
            try:
                price = float(a.get("base_token_price_usd") or 0)
                reserve = float(a.get("reserve_in_usd") or 0)
                fdv = float(a.get("fdv_usd") or 0) or None
                mcap = float(a.get("market_cap_usd") or 0) or None
                vol24 = float((a.get("volume_usd") or {}).get("h24") or 0)
                chg24 = float((a.get("price_change_percentage") or {}).get("h24") or 0)
                chg6 = float((a.get("price_change_percentage") or {}).get("h6") or 0)
                tx = (a.get("transactions") or {}).get("h24") or {}
                buys, sells = int(tx.get("buys") or 0), int(tx.get("sells") or 0)
                traders = int(tx.get("unique_traders") or 0)
            except Exception:
                continue
            if reserve < 30_000 or vol24 < 50_000 or price <= 0:
                continue
            if symbol in EXCLUDE or "USD" in symbol:
                continue
            age_days = None
            created = a.get("pool_created_at")
            if created:
                try:
                    dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                    age_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400
                except Exception:
                    pass
            buy_ratio = buys / (buys + sells) if buys + sells else 0.5
            turnover = vol24 / reserve if reserve else 0
            warnings = []
            # Оценка DEX 0..100
            s = score_between(buy_ratio, 0.45, 0.65, 25)
            s += score_between(turnover, 0.1, 1.5, 20) if turnover <= 4 else 6
            s += score_between(math.log10(max(reserve, 1)), 4.5, 6.0, 20)
            if -15 <= chg24 <= 60:
                s += 20
            elif chg24 > 60:
                s += clamp(20 - (chg24 - 60) * 0.12, 0, 20)
                warnings.append(f"уже +{chg24:.0f}% за 24ч — памп идёт, вход поздно")
            else:
                s += clamp(20 - (-15 - chg24) * 0.5, 0, 20)
            s += score_between(traders, 50, 800, 8)
            if age_days is None:
                s += 3
            elif age_days < 2:
                s += 1; warnings.append(f"пулу {age_days:.1f} дн. — максимальный риск rug pull")
            elif age_days < 14:
                s += 4; warnings.append(f"пулу {age_days:.0f} дн. — молодой токен")
            else:
                s += 7
            if reserve < 75_000:
                warnings.append(f"ликвидность всего {fmt_money(reserve)} — выход может обрушить цену")
            if fdv and fdv > 500_000_000:
                s -= 8
            pools.append({
                "symbol": symbol, "name": token.get("name"), "network": network,
                "dex": included.get((rel.get("dex", {}).get("data") or {}).get("id"), {}).get("attributes", {}).get("name"),
                "pool": a.get("name"), "price": price, "reserve_usd": reserve,
                "volume_24h": vol24, "fdv": fdv, "market_cap": mcap,
                "change_24h": chg24, "change_6h": chg6,
                "buy_ratio_24h": buy_ratio, "buys_24h": buys, "sells_24h": sells,
                "traders_24h": traders, "age_days": age_days,
                "score_dex": round(clamp(s, 0, 100), 1), "warnings": warnings,
            })
    pools.sort(key=lambda x: x["score_dex"], reverse=True)
    return pools


PULSE_STATE = os.path.join(BASE, "pulse_state.json")
RUNE_LEVELS = [0.431, 0.428, 0.425, 0.410, 0.449, 0.455, 0.480]

def run_pulse():
    """Часовой пульс между полными сканами: watchlist ранних кандидатов + RUNE.
    Ловит пробуждение объёма/OI и пересечение уровней RUNE, а не ждёт полный скан."""
    with open(LATEST_JSON) as f:
        latest = json.load(f)
    rows = latest.get("rows", [])
    watch = sorted(rows, key=lambda x: x.get("score_early", 0), reverse=True)[:30]
    # squeeze-кандидаты вне топ-30: перегруженные шорты + проснувшийся объём + скрытый покупатель
    for r in rows:
        if r not in watch and (r.get("funding_bybit") or 0) <= -0.0005 and (r.get("vol_ratio_14d") or 0) >= 1.8 and (r.get("hidden_buyer") or 0) >= 55:
            watch.append(r)
    rune = next((r for r in rows if r["base"] == "RUNE"), None)
    if rune and rune not in watch:
        watch.append(rune)
    bybit, _ = get_bybit_futures()
    live = {r["base"]: r for r in bybit}
    prev = {}
    if os.path.exists(PULSE_STATE):
        try:
            with open(PULSE_STATE) as f:
                prev = json.load(f)
        except Exception:
            prev = {}
    alerts, state = [], {}
    for r in watch:
        base = r["base"]
        cur = live.get(base)
        if not cur:
            continue
        state[base] = {"price": cur["price"], "oi": cur.get("open_interest_usd"),
                       "ts": datetime.now(timezone.utc).isoformat()}
        p = prev.get(base)
        price_chg = pct(cur["price"], p["price"]) if p and p.get("price") else None
        oi_chg = pct(cur["open_interest_usd"], p["oi"]) if p and p.get("oi") and cur.get("open_interest_usd") else None
        reasons = []
        if base == "RUNE" and p and p.get("price"):
            for lvl in RUNE_LEVELS:
                if (p["price"] - lvl) * (cur["price"] - lvl) < 0:
                    reasons.append(f"RUNE пересёк уровень ${lvl:.3f}: было ${p['price']:.4f}, сейчас ${cur['price']:.4f}")
        if oi_chg is not None and oi_chg > 10 and price_chg is not None and abs(price_chg) < 3:
            reasons.append(f"OI +{oi_chg:.0f}% за час при цене {price_chg:+.1f}% — позицию набирают тихо")
        fund = cur.get("funding_bybit")
        if fund is not None and fund <= -0.0005 and (r.get("vol_ratio_14d") or 0) >= 1.8 and (r.get("hidden_buyer") or 0) >= 55 and (price_chg is None or abs(price_chg) < 3):
            reasons.append(f"топливо squeeze: фандинг {fund*100:.2f}%/8ч, объём x{r.get('vol_ratio_14d'):.1f}, скрытый покупатель {r.get('hidden_buyer'):.0f}, цена ещё плоская — шорты перегружены до движения")
        if price_chg is not None and price_chg > 8:
            reasons.append(f"цена +{price_chg:.1f}% за час — движение началось")
        if price_chg is not None and price_chg < -10:
            reasons.append(f"цена {price_chg:.1f}% за час — резкий пролив")
        # 4ч объём только для монет с ранним сигналом
        conf = None
        if r.get("score_early", 0) >= 62:
            try:
                k4 = get_klines(r, interval="4h", limit=42)
                if len(k4) >= 24:
                    recent, prior = k4[-6:], k4[-30:-6]  # сутки против предыдущих 4
                    qv_r = sum(x["quote_volume"] for x in recent)
                    qv_p = sum(x["quote_volume"] for x in prior) / 4 if prior else qv_r
                    tb = sum(x["taker_buy_quote"] for x in recent) / qv_r if qv_r else 0.5
                    ret_1d = pct(recent[-1]["close"], recent[0]["open"])
                    accel = qv_r / qv_p if qv_p else 1.0
                    conf = {"vol_accel_1d": round(accel,2), "taker_buy_1d": round(tb,4), "ret_1d": round(ret_1d,2)}
                    prev_conf = (p or {}).get("conf") or {}
                    if accel > 2.0 and abs(ret_1d) < 8 and tb > 0.53 and prev_conf.get("vol_accel_1d", 0) <= 2.0:
                        reasons.append(f"объём за сутки x{accel:.1f} при цене {ret_1d:+.1f}% и taker-buy {tb*100:.0f}% — пробуждение до движения")
            except Exception as e:
                print(f"WARN pulse 4h {base}: {e}", file=sys.stderr)
        if conf:
            state[base]["conf"] = conf
        if reasons:
            alerts.append({"base": base, "price": cur["price"], "score_early": r.get("score_early"),
                           "score": r.get("score"), "tier": r.get("tier"),
                           "price_change_1h_pct": round(price_chg,2) if price_chg is not None else None,
                           "oi_change_1h_pct": round(oi_chg,2) if oi_chg is not None else None,
                           "funding_bybit": cur.get("funding_bybit"), "confirm": conf,
                           "reasons": reasons})
    with open(PULSE_STATE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    print(json.dumps({"pulse_at_utc": datetime.now(timezone.utc).isoformat(),
                      "watchlist_size": len(watch), "alerts": alerts},
                     ensure_ascii=False, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=1000)
    ap.add_argument("--journal", action="store_true", help="записать сигналы в журнал для последующей проверки точности")
    ap.add_argument("--pulse", action="store_true", help="часовой пульс watchlist и RUNE между полными сканами")
    args = ap.parse_args()
    if args.pulse:
        run_pulse()
        return

    prev = {}
    if os.path.exists(LATEST_JSON):
        try:
            with open(LATEST_JSON) as f:
                prev = {r["base"]: r for r in json.load(f).get("rows", [])}
        except Exception:
            prev = {}

    universe = get_universe(args.limit)
    binance_count = sum(1 for r in universe if r.get("venue") == "binance")
    if binance_count < 200:
        print(f"ABORT scan quality: Binance venue only {binance_count}, keeping previous snapshot", file=sys.stderr); sys.exit(2)
        return 2
    excluded_rwa = universe[0].get("excluded_rwa", 0) if universe else 0
    no_venue = [r["base"] for r in universe if not r.get("venue")]
    print(f"Universe Bybit futures crypto: {len(universe)} монет, исключено RWA/акций/сырья: {excluded_rwa}, без спот-площадки: {len(no_venue)} {no_venue}", file=sys.stderr)
    klines = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(get_klines, r): r for r in universe if r.get("venue")}
        for fut in as_completed(futs):
            r = futs[fut]
            try:
                klines[r["base"]] = fut.result()
            except Exception as e:
                print(f"WARN klines {r['base']}@{r.get('venue')}: {e}", file=sys.stderr)
    # BTC как бенчмарк режима
    btc_k = klines.get("BTC", [])
    btc_closes = [x["close"] for x in btc_k[:-1]] if len(btc_k) > 2 else []
    btc_ret = {}
    for d in (7, 14, 30):
        btc_ret[d] = pct(btc_closes[-1], btc_closes[-1-d]) if len(btc_closes) > d else 0.0
    rows = []
    for r in universe:
        if r["base"] in klines:
            m = metrics(r, klines[r["base"]], btc_ret)
            if m:
                rows.append(m)
    rows.sort(key=lambda x: x["score"], reverse=True)
    for r in rows:
        r["class"] = classify(r["score"])
        p = prev.get(r["base"])
        r["score_delta"] = round(r["score"] - p["score"], 1) if p else None
        r["weak_delta"] = round(r["score_weak"] - p["score_weak"], 1) if p and p.get("score_weak") is not None else None
        r["early_delta"] = round(r["score_early"] - p["score_early"], 1) if p and p.get("score_early") is not None else None
        r["hb_delta"] = round((r.get("hidden_buyer") or 0) - (p.get("hidden_buyer") or 0), 1) if p else None
        r["trap_delta"] = round((r.get("trap_index") or 0) - (p.get("trap_index") or 0), 1) if p else None
        r["funding_delta"] = round((r.get("funding_bybit") or 0) - (p.get("funding_bybit") or 0), 6) if p and r.get("funding_bybit") is not None and p.get("funding_bybit") is not None else None
        r["prev_price"] = p["price"] if p else None
        # Ранний деривативный след: OI растёт при плоской цене = кто-то набирает позицию
        if p and p.get("open_interest_usd") and r.get("open_interest_usd") and p.get("price"):
            r["oi_change_pct"] = pct(r["open_interest_usd"], p["open_interest_usd"])
            r["price_change_scan_pct"] = pct(r["price"], p["price"])
            if r["oi_change_pct"] > 8 and abs(r["price_change_scan_pct"]) < 3:
                r["reasons"].append(f"OI Bybit +{r['oi_change_pct']:.0f}% с прошлого скана при цене {r['price_change_scan_pct']:+.1f}% — позицию набирают тихо")
                r["score_early"] = round(clamp(r["score_early"] + 5, 0, 100), 1)
        else:
            r["oi_change_pct"] = None
            r["price_change_scan_pct"] = None
    weak_rows = sorted([r for r in rows if r["tier"] == "C"],
                       key=lambda x: x["score_weak"], reverse=True)

    # v24: индекс предвестников пампа (разбор ARK 15.12): топливо squeeze до движения
    # Конфликт с билетом (урок TRX 16.12, индекс 57.7): план траншами по рынку
    # выше зоны активного билета той же монеты запрещён — вход задаёт билет.
    _active_tickets = {}
    try:
        with open(os.path.join(BASE, "ticket_registry.json")) as _f:
            for _base, _t in (json.load(_f) or {}).items():
                if _t.get("status") != "active":
                    continue
                try:
                    if datetime.fromisoformat(_t["expires_utc"]) <= datetime.now(timezone.utc):
                        continue
                except Exception:
                    pass
                if _t.get("zone_high"):
                    _active_tickets[_base] = _t
    except Exception:
        _active_tickets = {}
    for r in rows:
        parts={}; reasons=[]
        fund=r.get("funding_bybit") or 0
        parts["squeeze_fuel"]=round(clamp(-fund/0.001,0,1)*25,1) if fund<0 else 0
        if fund<=-0.0005: reasons.append(f"фандинг {fund*100:.2f}%/8ч — шорты перегружены")
        # фандинг-тренд (урок ARK): скорость ухудшения за скан, не только уровень
        fd=r.get("funding_delta")
        parts["funding_trend"]=round(clamp(-fd/0.0005,0,1)*5,1) if (fd is not None and fd<0 and fund<0) else 0
        if fd is not None and fd<=-0.0001 and fund<0: reasons.append(f"фандинг ухудшается: {fd*100:+.3f} п.п. за скан")
        parts["vol_wake"]=round(clamp(((r.get("vol_ratio_14d") or 0)-1)/2,0,1)*20,1)
        if 1.8<=(r.get("vol_ratio_14d") or 0)<=6: reasons.append(f"объём x{r['vol_ratio_14d']:.1f} при плоской цене")
        parts["hidden_buyer"]=round(clamp((r.get("hidden_buyer") or 0)/80,0,1)*20,1)
        if (r.get("hidden_buyer") or 0)>=55: reasons.append(f"скрытый покупатель {r['hidden_buyer']:.0f}")
        # аномалия покупателя: ускорение потока + CVD + нарезка сделок
        ba=0
        if (r.get("taker_buy_delta") or 0)>0.02: ba+=4; reasons.append(f"поток покупок ускоряется +{(r['taker_buy_delta'])*100:.1f} п.п.")
        if r.get("cvd_divergence")=="bullish": ba+=4; reasons.append("CVD вверх при цене вниз — покупатель поглощает")
        if (r.get("trades_ratio") or 0)>1.3 and (r.get("trade_size_ratio") or 1)<0.9: ba+=3; reasons.append("сделок больше, чек меньше — нарезка покупателя")
        parts["buyer_anomaly"]=ba
        oi_m=r.get("oi_mcap") or 0
        parts["oi_crowd"]=round(clamp(oi_m/0.15,0,1)*10,1)
        if oi_m>=0.05: reasons.append(f"OI {oi_m*100:.0f}% капитализации")
        parts["base_flat"]=round(clamp(1-abs(r.get("ret_7d") or 0)/15,0,1)*10,1) if abs(r.get("ret_7d") or 0)<15 else 0
        wf=r.get("whale_flow") or {}
        parts["whale"]=round(clamp((wf.get("net_per_hour") or 0)/50000,0,1)*10,1) if wf else 0
        if wf and (wf.get("net_per_hour") or 0)>20000: reasons.append(f"крупные покупки нетто ${wf['net_per_hour']:,.0f}/час")
        dv=r.get("bybit_divergence_pct")
        parts["dislocation"]=5.0 if dv is not None and abs(dv)>=2 else 0
        if dv is not None and abs(dv)>=2: reasons.append(f"дислокация площадок {dv:+.1f}%")
        score=round(clamp(sum(parts.values())-(r.get("trap_index") or 0)*0.2,0,100),1)
        # корректность: один фандинг без объёма и покупателя — не предвестник; уже пошла/обвал — не закупка
        if (r.get("ret_7d") or 0)>20 or (r.get("change_24h") or 0)>15: score=min(score,40)
        if (r.get("ret_14d") or 0)>35 or (r.get("ret_30d") or 0)>40: score=min(score,40)  # памп уже был в окне, объём раздут им
        if (r.get("ret_14d") or 0)<-30: score=min(score,35)
        if (r.get("hidden_buyer") or 0)<25: score=min(score,45)
        if (r.get("vol_ratio_14d") or 0)>6: score=min(score,45)  # объём раздут событием, не пробуждение
        if (r.get("pos_30d") or 0)<0.12: score=min(score,45)  # дно диапазона, падающий нож
        if (r.get("pos_30d") or 0)>0.88 and (r.get("ret_7d") or 0)>10: score=min(score,40); reasons.append("исчерпание у сопротивления: верх диапазона после роста")
        if (r.get("hidden_buyer") or 0)<45: score=min(score,45)  # у ARK было 60, слабый покупатель не предвестник
        if (r.get("taker_buy_14d") or 0)<0.51: score=min(score,45)  # продавцы сильнее, squeeze без покупателя не работает
        if (r.get("vol_ratio_14d") or 0)<1.2: score=min(score,45)
        if (r.get("quote_volume_24h") or 0)<100000: score=min(score,30)
        uc=r.get("unlock_calendar") or {}
        if any(e.get("tier")=="veto" for e in uc.get("events",[])): score=min(score,20)
        # план траншей только при полном совпадении топлива и покупателя (правило 15.12):
        # подготовка без совпадения — честный ноль с названной недостающей ногой, без траншей по рынку
        blockers=[]
        if fund>-0.0005: blockers.append(f"нет топлива: фандинг {fund*100:.3f}%/8ч, нужен ≤−0.05%")
        if (r.get("hidden_buyer") or 0)<45: blockers.append(f"нет покупателя: скрытый {r.get('hidden_buyer') or 0:.0f}, нужен 45+")
        if (r.get("taker_buy_14d") or 0)<0.51: blockers.append(f"taker-buy {(r.get('taker_buy_14d') or 0)*100:.0f}%, нужен 51%+")
        if ba<=0: blockers.append("нет аномалий покупателя (ускорение/CVD/нарезка)")
        vr=r.get("vol_ratio_14d") or 0
        if vr<1.2 or vr>6: blockers.append(f"объём x{vr:.1f} вне полосы x1.2–6")
        if score<50: blockers.append(f"индекс {score} ниже 50")
        _ticket = _active_tickets.get(r["base"])
        if _ticket and (r.get("price") or 0) > _ticket["zone_high"]:
            _dist = (r["price"] / _ticket["zone_high"] - 1) * 100
            blockers.append(
                f"конфликт с билетом: цена {r['price']:.6g} выше зоны "
                f"{_ticket.get('zone_low', 0):.6g}–{_ticket['zone_high']:.6g} "
                f"на {_dist:.1f}%, транш по рынку запрещён, вход только лимитом по билету")
        plan=None
        if not blockers:
            px=r["price"]; sup=r.get("support") or px*0.94; atr=r.get("atr14") or px*0.03
            atr_pct=(r.get("atr14_pct") or 3)/100
            # зона и транши от волатильности и силы сигнала, не шаблон
            width=min(max(atr_pct*0.8,0.015),0.06)
            stop=max(sup-0.8*atr,px*(1-max(width*2.2,0.05)))
            risk_pct=0.5 if score>=65 else 0.35 if score>=55 else 0.25
            w1=60 if score>=60 else 40
            t1=max(r.get("resistance") or px*1.15,px*(1+width*3))
            rr=round((t1-px)/max(px-stop,px*0.01),2)
            if rr>=1.8:
                plan={"action":"ЗАКУПКА ТРАНШАМИ",
                      "zone":[round(px*(1-width),8),round(px,8)],
                      "tranches":[{"price":round(px,8),"weight_pct":w1},{"price":round(px*(1-width),8),"weight_pct":100-w1}],
                      "stop":round(stop,8),"targets":[round(t1,8),round(px*(1+max(width*6,0.20)),8)],
                      "rr":rr,
                      "risk_pct":risk_pct,
                      "cancel":"фандинг развернулся в плюс, объём иссяк или закрытие дня ниже стопа"}
            else:
                blockers.append(f"R:R 1:{rr} хуже минимального 1:1.8")
        r["pump"]={"score":score,"parts":parts,"reasons":reasons[:4],"plan":plan,"blockers":blockers}

    early_rows = sorted(rows, key=lambda x: x["score_early"], reverse=True)
    tier_counts = {t: sum(1 for r in rows if r["tier"] == t) for t in ("A", "B", "C")}
    venue_counts = {}
    for r in rows:
        venue_counts[r["venue"]] = venue_counts.get(r["venue"], 0) + 1

    # 4ч-подтверждение для топ ранних кандидатов: дневная свеча запаздывает,
    # а памп начинается внутри дня. Смотрим последние 3 дня по 4ч.
    def confirm_4h(r):
        try:
            k4 = get_klines(r, interval="4h", limit=42)
        except Exception:
            return r["base"], None
        if len(k4) < 24:
            return r["base"], None
        recent, prior = k4[-12:], k4[-36:-12]  # 2 дня против предыдущих 4
        qv_r = sum(x["quote_volume"] for x in recent)
        qv_p = sum(x["quote_volume"] for x in prior) / 2 if prior else qv_r
        tb_r = sum(x["taker_buy_quote"] for x in recent) / qv_r if qv_r else 0.5
        ret_2d = pct(recent[-1]["close"], recent[0]["open"])
        vol_accel = qv_r / qv_p if qv_p else 1.0
        rng = (max(x["high"] for x in recent) - min(x["low"] for x in recent)) / recent[-1]["close"] * 100
        closes4 = [x["close"] for x in k4]
        def ema4(vals, n):
            a = 2/(n+1); v = vals[0]
            for x in vals[1:]: v = a*x + (1-a)*v
            return v
        e20, e50 = ema4(closes4, 20), ema4(closes4, 50)
        trend4 = "up" if closes4[-1] > e20 > e50 else "down" if closes4[-1] < e20 < e50 else "range"
        trs4 = [max(k4[i]["high"]-k4[i]["low"], abs(k4[i]["high"]-k4[i-1]["close"]), abs(k4[i]["low"]-k4[i-1]["close"])) for i in range(1, len(k4))]
        atr4_pct = mean(trs4[-14:]) / closes4[-1] * 100 if closes4[-1] else 0
        tb_24 = sum(x["taker_buy_quote"] for x in k4[-6:]) / max(1e-9, sum(x["quote_volume"] for x in k4[-6:]))
        return r["base"], {"taker_buy_4h_2d": round(tb_r, 4), "vol_accel_4h": round(vol_accel, 2),
                           "ret_2d": round(ret_2d, 2), "range_2d_pct": round(rng, 2),
                           "trend_4h": trend4, "atr4_pct": round(atr4_pct, 2),
                           "taker_buy_4h_24h": round(tb_24, 4),
                           "swing_high_4h": max(x["high"] for x in k4[-42:]),
                           "swing_low_4h": min(x["low"] for x in k4[-42:])}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for base, conf in ex.map(confirm_4h, early_rows[:60]):
            if conf:
                for r in rows:
                    if r["base"] == base:
                        r["confirm_4h"] = conf
                        # Ускорение объёма при ещё плоской цене — самый ранний след
                        if conf["vol_accel_4h"] > 1.6 and abs(conf["ret_2d"]) < 6 and conf["taker_buy_4h_2d"] > 0.52:
                            r["score_early"] = round(clamp(r["score_early"] + 6, 0, 100), 1)
                            r["reasons"].append(f"4ч: объём x{conf['vol_accel_4h']:.1f} за 2 дня при цене {conf['ret_2d']:+.1f}% и taker-buy {conf['taker_buy_4h_2d']*100:.0f}% — пробуждение до движения")
                        elif conf["ret_2d"] > 18:
                            r["warnings"].append(f"4ч: уже +{conf['ret_2d']:.0f}% за 2 дня — движение началось, ранним входом это уже не назвать")
    # Глубина стакана и проскальзывание по ВСЕМ монетам скана, каждая на своей спот-площадке
    def depth_of(r):
        sb = r.get("spot_base") or r["base"]
        venue = r.get("venue") or "binance"
        try:
            if venue == "binance":
                d = fetch_json(f"https://data-api.binance.vision/api/v3/depth?symbol={sb}USDT&limit=1000", timeout=10, retries=1)
                raw_bids, raw_asks = d.get("bids", []), d.get("asks", [])
            elif venue == "mexc":
                d = fetch_json(f"https://api.mexc.com/api/v3/depth?symbol={sb}USDT&limit=1000", timeout=10, retries=1)
                raw_bids, raw_asks = d.get("bids", []), d.get("asks", [])
            elif venue == "gate":
                d = fetch_json(f"https://api.gateio.ws/api/v4/spot/order_book?currency_pair={sb}_USDT&limit=1000", timeout=10, retries=1)
                raw_bids, raw_asks = d.get("bids", []), d.get("asks", [])
            elif venue == "bitget":
                d = fetch_json(f"https://api.bitget.com/api/v2/spot/market/orderbook?symbol={sb}USDT&limit=150", timeout=10, retries=1).get("data", {})
                raw_bids, raw_asks = d.get("bids", []), d.get("asks", [])
            elif venue == "okx":
                data = fetch_json(f"https://www.okx.com/api/v5/market/books?instId={sb}-USDT&sz=400", timeout=10, retries=1).get("data", [])
                d = data[0] if data else {}
                raw_bids, raw_asks = d.get("bids", []), d.get("asks", [])
            else:
                return r["base"], None
        except Exception:
            return r["base"], None
        bids = [(float(x[0]), float(x[1])) for x in raw_bids if len(x) >= 2]
        asks = [(float(x[0]), float(x[1])) for x in raw_asks if len(x) >= 2]
        if not bids or not asks:
            return r["base"], None
        mid = (bids[0][0] + asks[0][0]) / 2
        def depth_usd(levels, pct):
            return sum(px*q for px, q in levels if abs(px/mid - 1) <= pct)
        def slippage(levels, usd):
            spent = got = 0.0
            for px, q in levels:
                take = min(usd - spent, px*q)
                if take <= 0: break
                spent += take; got += take/px
                if spent >= usd: break
            if spent < usd or not got:
                return None
            return round(abs((spent/got)/mid - 1) * 100, 3)
        return r["base"], {
            "venue": venue,
            "spread_bps": round((asks[0][0]-bids[0][0])/mid*10000, 1),
            "depth_bid_1pct": round(depth_usd(bids, 0.01)),
            "depth_ask_1pct": round(depth_usd(asks, 0.01)),
            "depth_bid_2pct": round(depth_usd(bids, 0.02)),
            "depth_ask_2pct": round(depth_usd(asks, 0.02)),
            "slip_buy_5k_pct": slippage(asks, 5000),
            "slip_sell_5k_pct": slippage(bids, 5000),
            "slip_sell_25k_pct": slippage(bids, 25000),
        }
    with ThreadPoolExecutor(max_workers=12) as ex:
        for base_sym, dep in ex.map(depth_of, rows):
            if dep:
                for r in rows:
                    if r["base"] == base_sym:
                        r["depth"] = dep
    # v10: long/short толпы OKX для топ-80 (Binance futures с сервера недоступен)
    def ls_of(r):
        try:
            d = fetch_json(f"https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={r['base']}&period=1H", timeout=10, retries=0)
            if d.get("code") == "0" and d.get("data"):
                return r["base"], float(d["data"][0][1])
        except Exception:
            pass
        return r["base"], None
    with ThreadPoolExecutor(max_workers=12) as ex:
        for base_sym, ls in ex.map(ls_of, rows):
            if ls:
                for r in rows:
                    if r["base"] == base_sym:
                        r["ls_ratio_okx"] = round(ls, 2)
                        if ls > 2.5:
                            r["trap_index"] = round(clamp((r.get("trap_index") or 0) + 10, 0, 100), 1)
                            r["warnings"].append(f"толпа OKX long/short {ls:.1f} — лонги перегружены")
    # v11: Gate — топ-трейдеры против толпы, OI 1/4/24ч, ликвидации
    def gate_stats(r):
        try:
            d = fetch_json(f"https://api.gateio.ws/api/v4/futures/usdt/contract_stats?contract={r['base']}_USDT&interval=1h&limit=25", timeout=10, retries=0)
            if not isinstance(d, list) or not d:
                return r["base"], None
            d = sorted(d, key=lambda x: x["time"])
            last = d[-1]
            def oi_chg(hours):
                if len(d) > hours and d[-1-hours].get("open_interest_usd"):
                    return round(pct(last["open_interest_usd"], d[-1-hours]["open_interest_usd"]), 2)
                return None
            return r["base"], {
                "crowd_ls_gate": round(last.get("lsr_account") or 0, 2),
                "top_ls_gate": round(last.get("top_lsr_size") or 0, 2),
                "top_ls_account_gate": round(last.get("top_lsr_account") or 0, 2),
                "oi_chg_1h": oi_chg(1), "oi_chg_4h": oi_chg(4), "oi_chg_24h": oi_chg(24),
                "liq_long_24h_usd": round(sum(x.get("long_liq_usd") or 0 for x in d[-24:])),
                "liq_short_24h_usd": round(sum(x.get("short_liq_usd") or 0 for x in d[-24:])),
            }
        except Exception:
            return r["base"], None
    with ThreadPoolExecutor(max_workers=12) as ex:
        for base_sym, gs in ex.map(gate_stats, rows):
            if gs:
                for r in rows:
                    if r["base"] == base_sym:
                        r["gate_stats"] = gs
                        if gs["crowd_ls_gate"] > 2.5 and gs["top_ls_gate"] < 1.0:
                            r["trap_index"] = round(clamp((r.get("trap_index") or 0) + 10, 0, 100), 1)
                            r["warnings"].append(f"толпа Gate long/short {gs['crowd_ls_gate']:.1f}, топ-трейдеры {gs['top_ls_gate']:.2f} — толпа против крупных")
    # v11: крупные спот-сделки Binance как след крупных кошельков (aggTrades)
    def whale_flow(r):
        if r.get("venue") != "binance":
            return r["base"], None
        sb = r.get("spot_base") or r["base"]
        try:
            d = fetch_json(f"https://data-api.binance.vision/api/v3/aggTrades?symbol={sb}USDT&limit=1000", timeout=10, retries=0)
        except Exception:
            return r["base"], None
        if not isinstance(d, list) or not d or not all(isinstance(x, dict) and "p" in x and "q" in x for x in d):
            return r["base"], None
        big_buy = big_sell = 0.0; big_n = 0
        for x in d:
            usd = float(x["p"]) * float(x["q"])
            if usd >= 25000:
                big_n += 1
                if x["m"]: big_sell += usd
                else: big_buy += usd
        window_min = round((d[-1]["T"] - d[0]["T"]) / 60000, 1) if len(d) > 1 else None
        return r["base"], {"big_buy_usd": round(big_buy), "big_sell_usd": round(big_sell),
                           "big_trades": big_n, "big_net_usd": round(big_buy - big_sell),
                           "window_min": window_min,
                           "net_per_hour_usd": round((big_buy - big_sell) / window_min * 60) if window_min else None}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for base_sym, wf in ex.map(whale_flow, rows):
            if wf:
                for r in rows:
                    if r["base"] == base_sym:
                        r["whale_flow"] = wf
    # v12: неочевидные открытые источники
    # Hyperliquid: фандинг, OI и премия mark/oracle одним запросом
    try:
        import urllib.request as _ur
        _req = _ur.Request("https://api.hyperliquid.xyz/info",
                           data=json.dumps({"type": "metaAndAssetCtxs"}).encode(),
                           headers={"Content-Type": "application/json"})
        with _ur.urlopen(_req, timeout=15) as _r:
            _hl = json.load(_r)
        _universe = _hl[0]["universe"]; _ctxs = _hl[1]
        _hl_map = {}
        for _u, _c in zip(_universe, _ctxs):
            if _u.get("isDelisted"):
                continue
            _hl_map[_u["name"]] = {
                "hl_funding": float(_c.get("funding") or 0),
                "hl_oi_usd": round(float(_c.get("openInterest") or 0) * float(_c.get("markPx") or 0)),
                "hl_premium_pct": round((float(_c.get("markPx") or 0) / float(_c.get("oraclePx") or 1) - 1) * 100, 3) if _c.get("oraclePx") else None,
            }
        for r in rows:
            if r["base"] in _hl_map:
                r["hyperliquid"] = _hl_map[r["base"]]
    except Exception as e:
        print(f"WARN hyperliquid: {e}", file=sys.stderr)
    # CoinGecko trending: социальный перегрев как контрсигнал
    try:
        _tr = fetch_json("https://api.coingecko.com/api/v3/search/trending", timeout=10, retries=0)
        _trend_syms = {c["item"]["symbol"].upper() for c in _tr.get("coins", [])}
        for r in rows:
            if r["base"] in _trend_syms:
                r["cg_trending"] = True
                if r["ret_7d"] > 10:
                    r["trap_index"] = round(clamp((r.get("trap_index") or 0) + 10, 0, 100), 1)
                    r["warnings"].append("в трендах CoinGecko после роста — толпа уже смотрит, вход хуже")
    except Exception as e:
        print(f"WARN coingecko trending: {e}", file=sys.stderr)
    # DexScreener boosts: оплаченное продвижение токена
    try:
        _boost = fetch_json("https://api.dexscreener.com/token-boosts/top/v1", timeout=10, retries=0)
        # матчинг по описанию признан ненадёжным и отключён: флаг не выставляется
    except Exception as e:
        print(f"WARN dexscreener: {e}", file=sys.stderr)
    # DeFiLlama стейблкоины: сухой порох рынка
    stable_ctx = None
    try:
        _st = fetch_json("https://stablecoins.llama.fi/stablecoincharts/all", timeout=15, retries=0)
        if isinstance(_st, list) and len(_st) > 31:
            _now = _st[-1]["totalCirculatingUSD"]["peggedUSD"]
            _7 = _st[-8]["totalCirculatingUSD"]["peggedUSD"]
            _30 = _st[-31]["totalCirculatingUSD"]["peggedUSD"]
            stable_ctx = {"supply_usd": round(_now), "chg_7d_pct": round(pct(_now, _7), 2),
                          "chg_30d_pct": round(pct(_now, _30), 2)}
    except Exception as e:
        print(f"WARN stablecoins: {e}", file=sys.stderr)
    # v13: DeFiLlama TVL и комиссии по кандидатам (кэш 6 часов)
    try:
        _cache_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llama_cache.json")
        _cache = {}
        if os.path.exists(_cache_path) and time.time() - os.path.getmtime(_cache_path) < 6 * 3600:
            _cache = json.load(open(_cache_path))
        else:
            _protos = fetch_json("https://api.llama.fi/protocols", timeout=20, retries=0)
            _fees = fetch_json("https://api.llama.fi/overview/fees?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true", timeout=20, retries=0)
            _fee_map = {}
            for _f in (_fees.get("protocols") or []):
                if _f.get("symbol"):
                    _fee_map[_f["symbol"].upper()] = {"fees_24h": _f.get("total24h"), "fees_30d": _f.get("total30d")}
            for _pr in _protos:
                _sym = (_pr.get("symbol") or "").upper()
                if not _sym or _sym == "-":
                    continue
                _cur = _cache.get(_sym)
                _tvl = _pr.get("tvl") or 0
                if _cur and (_cur.get("tvl") or 0) >= _tvl:
                    continue
                _cache[_sym] = {"name": _pr.get("name"), "tvl": _tvl,
                                "tvl_chg_7d": _pr.get("change_7d"), "tvl_chg_30d": _pr.get("change_1m"),
                                **_fee_map.get(_sym, {})}
            json.dump(_cache, open(_cache_path, "w"))
        for r in rows:
            _l = _cache.get(r["base"])
            if _l and (_l.get("tvl") or 0) > 0:
                _tm = round(_l["tvl"] / r["mcap"], 2) if r.get("mcap") else None
                # защита от коллизии символа: TVL на порядки выше капитализации без комиссий = чужой протокол
                if _tm is not None and _tm > 30 and not _l.get("fees_30d"):
                    continue
                r["llama"] = {**_l, "tvl_mcap": _tm, "match": "symbol"}
    except Exception as e:
        print(f"WARN llama: {e}", file=sys.stderr)
    # v15: собственный календарь разлоков
    try:
        _uc_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "unlock_calendar.json")
        if os.path.exists(_uc_path):
            _uc = json.load(open(_uc_path)).get("calendar", {})
            for r in rows:
                if r["base"] in _uc:
                    r["unlock_calendar"] = _uc[r["base"]]
    except Exception as e:
        print(f"WARN unlock calendar: {e}", file=sys.stderr)
    # v16: собственные аналоги — опционы Deribit и анонсы Binance
    options_ctx = None
    try:
        _opt = fetch_json("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=BTC&kind=option", timeout=15, retries=0)
        _res = _opt.get("result") or []
        if _res:
            _und = _res[0].get("underlying_price")
            _puts = sum(x.get("open_interest") or 0 for x in _res if x["instrument_name"].endswith("-P"))
            _calls = sum(x.get("open_interest") or 0 for x in _res if x["instrument_name"].endswith("-C"))
            _atm = min(_res, key=lambda x: abs(float(x["instrument_name"].split("-")[2]) - _und)) if _und else None
            options_ctx = {"btc_atm_iv": round(_atm["mark_iv"], 1) if _atm and _atm.get("mark_iv") else None,
                           "put_call_oi": round(_puts / _calls, 2) if _calls else None,
                           "underlying": _und}
    except Exception as e:
        print(f"WARN deribit: {e}", file=sys.stderr)
    try:
        _ann = fetch_json("https://www.binance.com/bapi/composite/v1/public/cms/article/catalog/list/query?catalogId=48&pageNo=1&pageSize=20", timeout=15, retries=0)
        _titles = [a.get("title") or "" for a in ((_ann.get("data") or {}).get("articles") or [])]
        for r in rows:
            _hits = [t for t in _titles if f"({r['base']})" in t or f" {r['base']} " in t]
            if _hits:
                r["catalyst"] = _hits[0][:140]
    except Exception as e:
        print(f"WARN binance ann: {e}", file=sys.stderr)
    # v18: skew опционов BTC по страйкам Deribit
    try:
        _opt2 = fetch_json("https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency=BTC&kind=option", timeout=15, retries=0)
        _res2 = _opt2.get("result") or []
        if _res2 and options_ctx:
            _und2 = _res2[0].get("underlying_price")
            _puts_iv = [x["mark_iv"] for x in _res2 if x["instrument_name"].endswith("-P") and x.get("mark_iv") and float(x["instrument_name"].split("-")[2]) < _und2 * 0.95]
            _calls_iv = [x["mark_iv"] for x in _res2 if x["instrument_name"].endswith("-C") and x.get("mark_iv") and float(x["instrument_name"].split("-")[2]) > _und2 * 1.05]
            if _puts_iv and _calls_iv:
                options_ctx["skew_put_minus_call_iv"] = round(mean(_puts_iv) - mean(_calls_iv), 1)
    except Exception as e:
        print(f"WARN skew: {e}", file=sys.stderr)
    # v19: расхождение цены Bybit perp и спота Binance цифрой
    try:
        _spot = {}
        for _t in fetch_json("https://data-api.binance.vision/api/v3/ticker/price", timeout=15, retries=0):
            if _t["symbol"].endswith("USDT"):
                _spot[_t["symbol"][:-4]] = float(_t["price"])
        for r in rows:
            _sp = _spot.get(r.get("spot_base") or r["base"])
            if _sp and r.get("bybit_price"):
                r["spot_price_binance"] = _sp
                _dv = pct(r["bybit_price"], _sp)
                r["bybit_divergence_pct"] = round(_dv, 3)
                if abs(_dv) >= 5:
                    r["warnings"].append(f"расхождение Bybit и спота Binance {_dv:+.1f}% — дислокация площадок, цена контракта отстаёт/опережает спот")
    except Exception as e:
        print(f"WARN divergence: {e}", file=sys.stderr)
    # v10: фандинг z-score по собственной истории потока
    try:
        hist_path0 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flow_history.jsonl")
        fund_hist = {}
        if os.path.exists(hist_path0):
            for line in open(hist_path0):
                try:
                    snap0 = json.loads(line)
                except Exception:
                    continue
                for b0, vals0 in (snap0.get("rows") or {}).items():
                    if len(vals0) > 5 and vals0[5] is not None:
                        fund_hist.setdefault(b0, []).append(vals0[5])
        for r in rows:
            h = fund_hist.get(r["base"], [])
            if len(h) >= 24 and r.get("funding_bybit") is not None:
                mu = mean(h); sd = stdev(h)
                r["funding_z"] = round((r["funding_bybit"] - mu) / sd, 2) if sd > 0 else 0.0
    except Exception as e:
        print(f"WARN funding z: {e}", file=sys.stderr)
    # v8: собственный датасет истории потока/OI/фандинга (снимок каждого скана)
    try:
        hist_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flow_history.jsonl")
        snap = {"ts": datetime.now(timezone.utc).isoformat(),
                "rows": {r["base"]: [round(r["price"], 8), round(r["taker_buy_14d"], 4),
                                     round(r.get("hidden_buyer") or 0, 1), round(r.get("trap_index") or 0, 1),
                                     r.get("open_interest_usd"), r.get("funding_bybit"),
                                     round(r.get("quote_volume_24h") or 0)] for r in rows}}
        with open(hist_path, "a") as f:
            f.write(json.dumps(snap, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"WARN flow history: {e}", file=sys.stderr)

    early_rows = sorted(rows, key=lambda x: x["score_early"], reverse=True)

    fear = None
    try:
        fear = fetch_json("https://api.alternative.me/fng/?limit=1")["data"][0]
    except Exception:
        pass
    now = datetime.now(timezone.utc)
    payload = {
        "generated_at_utc": now.isoformat(),
        "btc_ret": btc_ret,
        "fear_greed": fear, "stablecoins": stable_ctx, "options": options_ctx,
        "universe_size": len(rows),
        "tier_counts": tier_counts,
        "venue_counts": venue_counts,
        "excluded_rwa": excluded_rwa,
        "no_spot_venue": no_venue,
        "rows": rows,
    }
    os.makedirs(FILES_DIR, exist_ok=True)
    with open(LATEST_JSON, "w") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    if args.journal:
        journal_rows = {r["base"]: r for r in rows[:25]}
        for r in weak_rows[:25] + early_rows[:25]:
            journal_rows[r["base"]] = r
        with open(JOURNAL, "a") as f:
            for r in journal_rows.values():
                f.write(json.dumps({
                    "ts": now.isoformat(), "base": r["base"], "price": r["price"],
                    "score": r["score"], "score_weak": r["score_weak"], "score_early": r["score_early"], "tier": r["tier"], "venue": r["venue"],
                    "class": r["class"], "market_cap": r.get("market_cap"),
                    "ret_7d": round(r["ret_7d"],2), "taker_buy_14d": round(r["taker_buy_14d"],4),
                    "vol_ratio_14d": round(r["vol_ratio_14d"],2),
                }, ensure_ascii=False) + "\n")
    rune = next((r for r in rows if r["base"] == "RUNE"), None)

    def coin_block(r, score_key, label):
        out = []
        out.append(f"### {r['base']} — {label} {r[score_key]:.0f}/100 · тир {r['tier']} · спот {r['venue']}")
        out.append(f"Цена {fmt_price(r['price'])} · 24ч {r['change_24h']:+.1f}% · 7д {r['ret_7d']:+.1f}% · 14д {r['ret_14d']:+.1f}% · 30д {r['ret_30d']:+.1f}% · "
                   f"к BTC за 14д {r['excess_14d_vs_btc']:+.1f} п.п. · mcap {fmt_money(r.get('market_cap'))} · ранг {r.get('rank') or '—'} · "
                   f"спот 24ч {fmt_money(r['quote_volume_24h'])} · фьючерсы Bybit 24ч {fmt_money(r['futures_volume_24h'])}"
                   + (f" · OI {fmt_money(r['open_interest_usd'])}" if r.get("open_interest_usd") else "")
                   + (f" · funding {r['funding_bybit']*100:.3f}%/8ч" if r.get("funding_bybit") is not None else ""))
        conf = r.get("confirm_4h")
        out.append(f"Поток{' (прокси)' if r['flow_proxy'] else ''}: taker-buy 14д {r['taker_buy_14d']*100:.1f}%, устойчивость {r['persist_14d']*100:.0f}% дней, "
                   f"объём x{r['vol_ratio_14d']:.2f}, сжатие x{r['compression']:.2f}, позиция в 30д диапазоне {r['pos_30d']*100:.0f}%"
                   + (f" · 4ч: объём x{conf['vol_accel_4h']:.1f}, цена 2д {conf['ret_2d']:+.1f}%, taker-buy {conf['taker_buy_4h_2d']*100:.0f}%" if conf else ""))
        for reason in r["reasons"][:4]:
            out.append(f"- Плюс: {reason}")
        for warn in r["warnings"][:3]:
            out.append(f"- Риск: {warn}")
        out.append("")
        return out

    lines = []
    lines.append("# Агент скрытого накопления — последний скан")
    lines.append("")
    lines.append(f"Сгенерировано: {now.strftime('%Y-%m-%d %H:%M UTC')} · вселенная: все крипто-перпетуалы Bybit USDT, "
                 f"в скане {len(rows)} монет (тир A {tier_counts['A']}, B {tier_counts['B']}, слабые C {tier_counts['C']}); "
                 f"исключено акций/ETF/сырья/индексов: {excluded_rwa} · "
                 f"BTC 7д {btc_ret.get(7,0):+.1f}%, 14д {btc_ret.get(14,0):+.1f}%, 30д {btc_ret.get(30,0):+.1f}%"
                 + (f" · Fear & Greed {fear['value']} ({fear['value_classification']})" if fear else ""))
    lines.append("")
    lines.append("Три оценки: **ранняя** — поймать до движения (цена ещё плоская, база сжата, поток и объём уже просыпаются; "
                 "уже выросшие монеты жёстко штрафуются), **общая** — скрытое накопление, **слабая** — та же логика для тира C "
                 "с учётом малой капитализации и тонкого стакана. Это не рекомендация покупать: кандидатов агент дополнительно "
                 "проверяет по on-chain, разлокам, выручке и новостям.")
    lines.append("")
    lines.append("## Ранние кандидаты: до движения")
    lines.append("")
    for r in early_rows[:15]:
        lines += coin_block(r, "score_early", "ранняя оценка")
    lines.append("## Топ по общему накоплению")
    lines.append("")
    for r in rows[:10]:
        lines += coin_block(r, "score", "оценка")
    lines.append("## Слабые монеты (тир C)")
    lines.append("")
    for r in weak_rows[:15]:
        lines += coin_block(r, "score_weak", "слабая оценка")
    if rune:
        lines.append("## RUNE отдельно")
        lines.append("")
        lines += coin_block(rune, "score", "оценка")
    lines.append("## Как читать")
    lines.append("")
    lines.append("Агент ищет след покупателя, который прячется и ещё не сдвинул цену: много мелких агрессивных покупок, "
                 "объём просыпается при плоской цене, база сжата, минимумы повышаются, OI растёт тихо, фандинг не перегрет, "
                 "а капитализация достаточно мала, чтобы движение могло быть большим. Монета, которая уже выросла, ранним "
                 "сигналом не считается, даже если объём красивый.")
    with open(REPORT, "w") as f:
        f.write("\n".join(lines) + "\n")

    keys = ("base","tier","venue","flow_proxy","score","score_weak","score_early","class","price",
            "change_24h","ret_7d","ret_14d","ret_30d","excess_14d_vs_btc","taker_buy_14d",
            "persist_14d","vol_ratio_14d","compression","pos_30d","market_cap","rank",
            "quote_volume_24h","futures_volume_24h","open_interest_usd","funding_bybit",
            "oi_mcap","oi_change_pct","confirm_4h","reasons","warnings",
            "score_delta","weak_delta","early_delta")
    print(json.dumps({
        "generated_at_utc": payload["generated_at_utc"],
        "universe_size": len(rows),
        "excluded_rwa": excluded_rwa,
        "tier_counts": tier_counts,
        "venue_counts": venue_counts,
        "no_spot_venue": no_venue,
        "btc_ret": btc_ret,
        "fear_greed": fear, "stablecoins": stable_ctx, "options": options_ctx,
        "early_top": [{k: r.get(k) for k in keys} for r in early_rows[:15]],
        "top": [{k: r.get(k) for k in keys} for r in rows[:10]],
        "weak_top": [{k: r.get(k) for k in keys} for r in weak_rows[:15]],
        "rune": ({k: rune.get(k) for k in keys} if rune else None),
        "report": REPORT,
    }, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()

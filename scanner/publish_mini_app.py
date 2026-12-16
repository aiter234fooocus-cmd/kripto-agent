#!/usr/bin/env python3
"""Обновляет снимок данных Mini App из latest.json и готовит index.html к публикации на GitHub Pages.
Использование: python3 publish_mini_app.py [--push]
Без --push только обновляет локальный index.html. С --push заливает index.html в публичный
репозиторий kripto-agent через github push-files (нужно подтверждение в чате).
Данных личной позиции, имени и секретов в Mini App нет.
"""
import json
import os
import re
import subprocess
import sys
from collections import Counter

BASE = os.path.dirname(os.path.abspath(__file__))
LATEST = os.path.join(BASE, "latest.json")
INDEX = os.environ.get("MINI_APP_INDEX") or (os.path.join(os.path.dirname(BASE), "index.html") if os.path.exists(os.path.join(os.path.dirname(BASE), "index.html")) else os.path.expanduser("~/workspace/goals/goal/files/render-mini-app/index.html"))


def compact(r):
    fdv = r.get("fdv") or 0
    mc = r.get("market_cap") or 0
    return {
        "b": r["base"], "sb": r.get("spot_base") or r["base"], "n": r.get("name") or r["base"],
        "t": r["tier"], "px": r["price"], "c24": round(r["change_24h"], 2),
        "r7": round(r["ret_7d"], 1), "r14": round(r["ret_14d"], 1),
        "r30": round(r["ret_30d"], 1), "r90": round(r.get("ret_90d") or 0, 1),
        "tb7": round(r["taker_buy_7d"], 3), "tb14": round(r["taker_buy_14d"], 3),
        "tb30": round(r.get("taker_buy_30d") or r["taker_buy_14d"], 3),
        "per": round(r["persist_14d"], 2), "vol": round(r["vol_ratio_14d"], 2),
        "comp": round(r["compression"], 2), "pos": round(r["pos_30d"], 2),
        "dd": round(r.get("drawdown_90d") or 0, 1), "mc": mc,
        "fdvr": round(r.get("fdv_ratio") or (fdv / mc if mc else 1.0), 2), "rank": r.get("rank"),
        "ven": r.get("venue"), "qv": r.get("quote_volume_24h") or 0,
        "oi": r.get("open_interest_usd") or 0, "oic": round(r.get("oi_change_pct") or 0, 2),
        "fund": r.get("funding_bybit"), "spr": round(r.get("spread_pct") or 0, 2),
        "sc": round(r["score"], 1), "ea": round(r["score_early"], 1),
        "wk": round(r["score_weak"], 1),
        "parts": [round((r.get("score_parts") or {}).get(k, 0), 1) for k in ("flow", "base", "rs", "liquidity", "timing")],
        "rsn": (r.get("reasons") or [])[:4], "wrn": (r.get("warnings") or [])[:4],
        "cls": r.get("class") or "нет сигнала",
        "ex14": round(r.get("excess_14d_vs_btc") or 0, 1),
        "lo": r["low_30d"], "hi": r["high_30d"],
        "cvd": round(r.get("cvd_ratio_14d") or 0, 3),
        "tsr": round(r.get("trade_size_ratio") or 1, 2),
        "hd": r.get("history_days") or 0, "proxy": 1 if r.get("flow_proxy") else 0,
        "ead": round(r.get("early_delta") or 0, 1), "scd": round(r.get("score_delta") or 0, 1),
        "atr": r.get("atr14"), "atrPct": r.get("atr14_pct"),
        "ema20": r.get("ema20"), "ema50": r.get("ema50"), "trend": r.get("trend"),
        "sup": r.get("support"), "supT": r.get("support_touches"),
        "res": r.get("resistance"), "resT": r.get("resistance_touches"),
        "poc": r.get("poc_60d"), "hb": r.get("hidden_buyer"), "trap": r.get("trap_index"), "depth": r.get("depth"), "c4": r.get("confirm_4h"), "r60": round(r.get("ret_60d") or 0, 1), "gate": r.get("gate_stats"), "hl": r.get("hyperliquid"), "llama": r.get("llama"), "unlock": r.get("unlock_calendar"), "div": r.get("bybit_divergence_pct"), "whale": r.get("whale_flow"), "ls": r.get("ls_ratio_okx"), "pump": r.get("pump"),
    }


def main():
    with open(LATEST) as f:
        latest = json.load(f)
    rows = latest.get("rows", [])
    venues = Counter(r.get("venue") for r in rows)
    classes = Counter(r.get("class") or "нет сигнала" for r in rows)
    data = {
        "meta": {
            "scan_utc": latest.get("generated_at_utc"),
            "universe": latest.get("universe_size") or len(rows),
            "tiers": latest.get("tier_counts") or {},
            "venues": dict(venues),
            "btc_ret": latest.get("btc_ret") or {},
            "fg": latest.get("fear_greed") or {}, "options": latest.get("options"), "stablecoins": latest.get("stablecoins"),
            "journal": {"total": len(rows), "scans": [latest.get("generated_at_utc")],
                        "classes": dict(classes)},
        },
        "coins": [compact(r) for r in rows],
    }
    with open(INDEX) as f:
        html = f.read()
    new_html, n = re.subn(r"(?:const|let) DATA = \{.*?\};\n",
                          "let DATA = " + json.dumps(data, ensure_ascii=False) + ";\n",
                          html, count=1, flags=re.S)
    if n != 1:
        raise SystemExit("DATA snapshot not found in index.html")
    with open(INDEX, "w") as f:
        f.write(new_html)
    print(f"index.html updated: {len(rows)} coins, scan {data['meta']['scan_utc']}, {len(new_html)} bytes")
    if "--push" in sys.argv:
        with open("/tmp/render-paths.bin", "wb") as f:
            f.write(b"index.html\x00stats.html\x00README.md\x00LICENSE\x00logo.svg\x00")
        subprocess.run(["/opt/hatch/bin/github", "push-files",
                        "--owner", "aiter234fooocus-cmd", "--repo", "kripto-agent",
                        "--branch", "main", "--message", "Update Mini App scan snapshot",
                        "--source-dir", os.path.dirname(INDEX),
                        "--paths-file", "/tmp/render-paths.bin"], check=True)
        print("pushed to GitHub Pages repo")


if __name__ == "__main__":
    main()

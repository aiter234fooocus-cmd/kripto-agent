#!/usr/bin/env python3
"""Собственный календарь разлоков — аналог платного DeFiLlama emissions.

Метод без платного API:
1. Известные события (seed) с датами и объёмами — проверяются вручную
   по открытым источникам и вносятся сюда.
2. Собственный трекинг циркулирующего предложения: каждый скан записываем
   circulating = market_cap / price и total = fdv / price по всем монетам.
   Скачок circulating = фактический разлок/эмиссия, виден без календаря.
3. Оценка давления предложения: доля ещё не в обращении (1 - circ/total),
   FDV/mcap, скорость эмиссии по истории предложения.
4. Тир риска: veto / downgrade / note по тем же правилам, что приняты
   для разлоков: до 14 дней и >5 суток объёма — вето; 15–45 дней —
   понижение; дальше или <1 суток объёма — пометка.
"""
import json, os, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
SUPPLY_HIST = os.path.join(BASE, "supply_history.jsonl")
OUT = os.path.join(BASE, "unlock_calendar.json")

# Известные события из открытых источников (проверено 2026-12-13)
SEED_EVENTS = [
    {"base": "ID", "date": "2026-12-22", "tokens": 69_870_000,
     "note": "разлок 69.87M ID, ~4.4% обращения", "source": "coinglass vesting"},
    {"base": "WAL", "date": "2026-12-27", "tokens": 53_500_000,
     "note": "разлок ~53.5M WAL, ~2% обращения", "source": "defillama unlocks"},
    {"base": "STRK", "date": "2026-12-15", "tokens": 127_000_000, "note": "ежемесячный разлок ранним участникам и инвесторам", "source": "tokenomist via tokentrace 2026-12-14"},
    {"base": "SEI", "date": "2026-12-15", "tokens": 55_560_000, "note": "ежемесячный разлок команды", "source": "tokenomist via tokentrace 2026-12-14"},
    {"base": "CRO", "date": "2026-12-16", "tokens": 1_170_000_000, "note": "разлок 2.25% обращения", "source": "tokenomist via tokentrace 2026-12-14"},
    {"base": "ARB", "date": "2026-12-16", "tokens": 92_650_000, "note": "ежемесячный разлок команды и инвесторов", "source": "tokenomist/defillama via search 2026-12-14"},
    {"base": "ERA", "date": "2026-12-17", "tokens": 23_470_000, "note": "разлок 6.21% обращения", "source": "tokenomist via tokentrace 2026-12-14"},
    {"base": "ZK", "date": "2026-12-18", "tokens": 173_000_000, "note": "ежемесячный разлок инвесторов и команды", "source": "defillama via klinescope 2026-12-14"},
    {"base": "ZRO", "date": "2026-12-20", "tokens": 23_280_000, "note": "ежемесячный разлок партнёрам и команде", "source": "tokenomist/defillama via search 2026-12-14"},
    {"base": "KAITO", "date": "2026-12-20", "tokens": 17_600_000, "note": "ежемесячный разлок экосистемы и команды", "source": "tokenomist/defillama via search 2026-12-14"},
    {"base": "LISTA", "date": "2026-12-20", "tokens": 33_440_000, "note": "разлок 4.82% обращения", "source": "tokenomist via tokentrace 2026-12-14"},
    {"base": "BR", "date": "2026-12-20", "tokens": 4_920_000, "note": "разлок Bedrock", "source": "tokenomist via tokentrace 2026-12-14"},
    {"base": "XPL", "date": "2026-12-25", "tokens": 227_780_000, "note": "ежемесячный разлок экосистемы и инвесторов", "source": "tokenomist/defillama via klinescope 2026-12-14"},
    {"base": "GRASS", "date": "2026-12-29", "tokens": 7_500_000, "note": "ежемесячный разлок участников и фонда", "source": "defillama via klinescope 2026-12-14"},
]


def main():
    latest = json.load(open(os.path.join(BASE, "latest.json")))
    rows = latest["rows"]
    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.date()
    # 1) запись предложения
    snap = {"ts": now.isoformat(), "rows": {}}
    for r in rows:
        if r.get("market_cap") and r.get("price"):
            circ = r["market_cap"] / r["price"]
            total = (r["fdv"] / r["price"]) if r.get("fdv") else None
            snap["rows"][r["base"]] = [round(circ), round(total) if total else None]
    with open(SUPPLY_HIST, "a") as f:
        f.write(json.dumps(snap) + "\n")
    # история для скорости эмиссии
    hist = []
    if os.path.exists(SUPPLY_HIST):
        for line in open(SUPPLY_HIST):
            try:
                hist.append(json.loads(line))
            except Exception:
                pass
    calendar = {}
    for r in rows:
        base = r["base"]
        circ = snap["rows"].get(base, [None, None])[0]
        total = snap["rows"].get(base, [None, None])[1]
        locked_share = None
        if circ and total and total > 0:
            locked_share = round(max(0.0, 1 - circ / total) * 100, 1)
        # скорость эмиссии по собственной истории (скачок circulating)
        emission_pct = None
        if len(hist) >= 2 and circ:
            old = hist[0]["rows"].get(base, [None])[0]
            days = max(1.0, (now - datetime.datetime.fromisoformat(hist[0]["ts"])).total_seconds() / 86400)
            if old:
                emission_pct = round((circ / old - 1) * 100 / days * 30, 2)  # % в месяц
        events = []
        for ev in SEED_EVENTS:
            if ev["base"] != base:
                continue
            d = datetime.date.fromisoformat(ev["date"])
            days_left = (d - today).days
            usd = ev["tokens"] * r["price"]
            vol_days = usd / r["quote_volume_24h"] if r.get("quote_volume_24h") else None
            if days_left < 0:
                tier = "passed"
            elif days_left <= 14 and vol_days and vol_days > 5:
                tier = "veto"
            elif days_left <= 45 and vol_days and vol_days >= 1:
                tier = "downgrade"
            else:
                tier = "note"
            events.append({**ev, "days_left": days_left, "usd": round(usd),
                           "volume_days": round(vol_days, 1) if vol_days else None,
                           "tier": tier})
        # давление предложения без известной даты
        pressure = None
        if locked_share is not None:
            if locked_share > 60:
                pressure = "высокое: в обращении меньшинство предложения"
            elif locked_share > 35:
                pressure = "среднее"
            elif locked_share > 10:
                pressure = "умеренное"
            else:
                pressure = "низкое: почти всё в обращении"
        if events or (locked_share is not None and locked_share > 35):
            calendar[base] = {"locked_share_pct": locked_share,
                              "fdv_ratio": r.get("fdv_ratio"),
                              "emission_pct_month": emission_pct,
                              "pressure": pressure, "events": events}
    out = {"ts": now.isoformat(), "supply_snapshots": len(hist),
           "coins_tracked": len(snap["rows"]), "calendar": calendar,
           "method": "seed-события + собственный трекинг циркулирующего предложения + доля заблокированного"}
    json.dump(out, open(OUT, "w"), ensure_ascii=False, indent=1)
    veto = [b for b, c in calendar.items() for e in c["events"] if e["tier"] == "veto"]
    print(json.dumps({"coins_tracked": out["coins_tracked"],
                      "supply_snapshots": len(hist),
                      "calendar_coins": len(calendar), "veto_now": veto,
                      "events": [e for c in calendar.values() for e in c["events"]]},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

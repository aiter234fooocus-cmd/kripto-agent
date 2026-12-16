#!/usr/bin/env python3
"""Цена молчания и карта пропущенных движений.

Цена молчания: кандидаты с ранней оценкой 65+, которым система отказала
в билете (блокеры/вето/ловушка/стакан), записываются с ценой. Через 7 дней
сравниваем их движение с BTC: если отклонённые в среднем падали сильнее
рынка, молчание сэкономило деньги; если росли — система слишком строгая.

Пропущенные движения: монеты +20% за 7 дней, которых не было в билетах.
Проверяем, какой индекс скрытого покупателя был у них в истории потока
до движения: был ли признак виден заранее.
"""
import json, os, sys, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import telegram_bot_service as svc

SILENCE = os.path.join(BASE, "silence_registry.json")
OUT = os.path.join(BASE, "silence_report.json")


def main():
    data = svc.latest()
    rows = data["rows"]
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        reg = json.load(open(SILENCE))
    except Exception:
        reg = {}
    btc = next((r for r in rows if r["base"] == "BTC"), None)
    # запись отклонённых кандидатов
    for r in rows:
        if r["score_early"] < 65:
            continue
        t = svc.trade_ticket(r)
        if not t["blockers"]:
            continue
        key = r["base"]
        cur = reg.get(key)
        if cur and cur["status"] == "open":
            continue
        reg[key] = {"status": "open", "recorded_utc": now.isoformat(),
                    "price": r["price"], "btc_price": btc["price"] if btc else None,
                    "early": r["score_early"], "hidden_buyer": r.get("hidden_buyer"),
                    "trap_index": r.get("trap_index"),
                    "blockers": t["blockers"][:3]}
    # оценка созревших (7 дней)
    evaluated = []
    for base, e in reg.items():
        if e["status"] != "open":
            if e.get("result"):
                evaluated.append(e["result"])
            continue
        recorded = datetime.datetime.fromisoformat(e["recorded_utc"])
        if now - recorded < datetime.timedelta(days=7):
            continue
        r = next((x for x in rows if x["base"] == base), None)
        if not r or not btc or not e.get("btc_price"):
            continue
        coin_ret = (r["price"] / e["price"] - 1) * 100
        btc_ret = (btc["price"] / e["btc_price"] - 1) * 100
        e["status"] = "evaluated"
        e["result"] = {"base": base, "coin_ret_7d": round(coin_ret, 1),
                       "btc_ret_7d": round(btc_ret, 1),
                       "excess_vs_btc": round(coin_ret - btc_ret, 1),
                       "blockers": e["blockers"]}
        evaluated.append(e["result"])
    json.dump(reg, open(SILENCE, "w"), ensure_ascii=False, indent=1)
    # пропущенные движения
    ticket_bases = {r["base"] for r in rows if not svc.trade_ticket(r)["blockers"]}
    missed = [{"base": r["base"], "ret_7d": round(r["ret_7d"], 1),
               "hidden_buyer": r.get("hidden_buyer"), "trap_index": r.get("trap_index"),
               "early": r["score_early"]}
              for r in rows if r["ret_7d"] >= 20 and r["base"] not in ticket_bases]
    missed.sort(key=lambda x: -x["ret_7d"])
    silence_value = None
    if evaluated:
        silence_value = round(-sum(e["excess_vs_btc"] for e in evaluated) / len(evaluated), 2)
    report = {"ts": now.isoformat(), "open_rejected": sum(1 for e in reg.values() if e["status"] == "open"),
              "evaluated": len(evaluated),
              "silence_value_pct_vs_btc": silence_value,
              "missed_moves_20pct": missed[:15]}
    json.dump(report, open(OUT, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Журнал исходов предвестников пампа: проверка механизма цифрами, а не верой.

Правила журнала:
- регистрируется только монета с планом закупки (индекс 50+ и полный гейт);
- отмена фиксирует момент и доходность на момент отмены (ret_at_cancel),
  а ret_pct продолжает идти до 7 суток для калибровки против BTC;
- после отмены или 7 суток новый квалифицирующийся план той же монеты —
  новый эпизод: прежний уходит в history, а не блокирует регистрацию навсегда;
- после 7 суток запись замораживается (evaluated_7d), цифры больше не плывут.
"""
import json, os
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
latest = json.load(open(os.path.join(BASE, "latest.json")))
reg_path = os.path.join(BASE, "pump_registry.json")
reg = json.load(open(reg_path)) if os.path.exists(reg_path) else {}
now = datetime.now(timezone.utc)
rows = {r["base"]: r for r in latest["rows"]}
# Монета может выпасть из скана (сбой свечей/метрик) — журнал не должен
# молча замораживаться: цена добирается из live-потока, выпадение помечается.
try:
    live = json.load(open(os.path.join(BASE, "live_prices.json"))).get("prices", {})
except Exception:
    live = {}
btc = rows.get("BTC", {}).get("price") or (live.get("BTCUSDT") or {}).get("price")


def price_of(base):
    r = rows.get(base)
    if r:
        return r["price"], False
    lp = (live.get(base + "USDT") or {}).get("price")
    return lp, True


def age_days(e):
    return (now - datetime.fromisoformat(e["created"])).total_seconds() / 86400


# Новый эпизод: прежняя запись отменена или старше 7 суток -> в history.
for r in latest["rows"]:
    p = r.get("pump") or {}
    if p.get("score", 0) >= 50 and p.get("plan"):
        old = reg.get(r["base"])
        if old and (old.get("cancelled") or age_days(old) >= 7):
            hist = old.pop("history", [])
            hist.append({k: v for k, v in old.items()})
            reg[r["base"]] = {"created": now.isoformat(), "price": r["price"],
                              "btc": btc, "score": p["score"], "history": hist}
        elif not old:
            reg[r["base"]] = {"created": now.isoformat(), "price": r["price"],
                              "btc": btc, "score": p["score"]}

for base, e in reg.items():
    price, missing = price_of(base)
    if not price or not btc or not e.get("btc") or e.get("evaluated_7d"):
        if missing:
            e["missing_from_scan"] = True
        continue
    e["missing_from_scan"] = missing
    e["last_price"] = price
    e["ret_pct"] = round((price / e["price"] - 1) * 100, 2)
    e["excess_vs_btc_pct"] = round(e["ret_pct"] - (btc / e["btc"] - 1) * 100, 2)
    e["age_days"] = round(age_days(e), 2)
    if e["age_days"] >= 7:
        e["evaluated_7d"] = True
        e["final_ret_pct"] = e["ret_pct"]
        e["final_excess_vs_btc_pct"] = e["excess_vs_btc_pct"]

for base, e in reg.items():
    r = rows.get(base)
    if r and not e.get("cancelled") and not e.get("evaluated_7d"):
        plan = (r.get("pump") or {}).get("plan") or {}
        reason = None
        if (r.get("funding_bybit") or 0) > 0:
            reason = "фандинг развернулся в плюс"
        elif (r.get("vol_ratio_14d") or 0) < 1.2:
            reason = "объём иссяк"
        elif plan.get("stop") and r["price"] < plan["stop"]:
            reason = "цена ниже стопа"
        if reason:
            e["cancelled"] = reason
            e["cancelled_at"] = now.isoformat()
            e["ret_at_cancel_pct"] = e.get("ret_pct")
            e["excess_at_cancel_pct"] = e.get("excess_vs_btc_pct")
    elif e.get("cancelled") and "cancelled_at" not in e:
        # Записи до этого исправления: момент отмены не восстанавливаем задним числом.
        e["cancelled_at"] = None
        e["ret_at_cancel_pct"] = None

tmp = reg_path + ".tmp"
with open(tmp, "w") as f:
    json.dump(reg, f, ensure_ascii=False, indent=1)
os.replace(tmp, reg_path)
print(json.dumps(reg, ensure_ascii=False, indent=1))

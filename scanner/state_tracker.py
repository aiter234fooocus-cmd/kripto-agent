#!/usr/bin/env python3
"""Отслеживает смену состояния монет лестницы решений между сканами.
Главный алерт системы — смена состояния, а не изменение оценки.
"""
import json, os, sys, datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import telegram_bot_service as svc
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state_snapshot.json")
HISTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ticket_history.jsonl")

def archive_ticket(base, entry, scan_dt, reason):
    """Append-only журнал прежнего плана: билет нельзя перезаписать
    новым, пока прежний с зоной, стопом и причиной закрытия не записан.
    Урок JST: пересоздание без исхода прежнего плана запрещено."""
    if not entry or entry.get("archived"):
        return False
    row = {"base": base, "archived_utc": scan_dt.isoformat(),
           "archive_reason": reason, "ticket": dict(entry)}
    with open(HISTORY, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    entry["archived"] = True
    return True

def main():
    data = svc.latest(); rows = data["rows"]
    current = {r["base"]: svc.decision_state(r)[0] for r in rows
               if svc.decision_state(r)[0] not in ("⚪ НЕТ СИГНАЛА",)}
    prev = {}
    if os.path.exists(STATE):
        prev = json.load(open(STATE))
    changes = []
    for base, st in current.items():
        if prev.get(base) and prev[base] != st:
            changes.append((base, prev[base], st))
    if changes:
        lag = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lag_journal.jsonl")
        prices = {r["base"]: r["price"] for r in rows}
        with open(lag, "a") as f:
            for base, old, new in changes:
                f.write(json.dumps({"scan": data.get("generated_at_utc"), "base": base,
                                    "from": old, "to": new, "price": prices.get(base)},
                                   ensure_ascii=False) + "\n")
    # Реестр билетов: срок жизни плана фиксируется при первом появлении,
    # а не сдвигается каждым сканом. Истёкший билет отменяется.
    reg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ticket_registry.json")
    try:
        reg = json.load(open(reg_path))
    except Exception:
        reg = {}
    scan_dt = datetime.datetime.fromisoformat((data.get("generated_at_utc") or "").replace("Z", "+00:00"))
    msk = datetime.timezone(datetime.timedelta(hours=3))
    for r in rows:
        t = svc.trade_ticket(r)
        base = r["base"]
        if t["blockers"]:
            if base in reg and reg[base].get("status") == "active":
                reg[base]["status"] = "cancelled"
                reg[base]["cancel_reason"] = "; ".join(t["blockers"][:2])
                archive_ticket(base, reg[base], scan_dt, "cancelled: " + reg[base]["cancel_reason"])
            continue
        cur = reg.get(base)
        if cur and cur.get("status") == "active":
            exp = datetime.datetime.fromisoformat(cur["expires_utc"])
            if scan_dt >= exp:
                cur["status"] = "expired"
                archive_ticket(base, cur, scan_dt, "expired unfilled or unresolved at expiry")
                # cur НЕ сбрасываем: иначе проверка «новый только через
                # 3 дня» ниже недостижима и билет пересоздавался сразу
            else:
                cur["last_price"] = r["price"]
                cur["in_zone"] = t["in_zone"]
                continue
        if cur and cur.get("status") == "expired":
            # после истечения новый билет только через 3 дня и не больше двух продлений
            exp = datetime.datetime.fromisoformat(cur["expires_utc"])
            if scan_dt < exp + datetime.timedelta(days=3) or cur.get("renewals", 0) >= 2:
                continue
            renewals = cur.get("renewals", 0) + 1
        else:
            renewals = 0
        # прежний план (отменённый/истёкший, ещё не в журнале) — в архив
        # ДО перезаписи; без этого новый билет стирал исход прежнего
        if cur:
            archive_ticket(base, cur, scan_dt, "replaced by new ticket")
        exp = scan_dt + datetime.timedelta(days=7)
        reg[base] = {"status": "active", "renewals": renewals,
                     "created_utc": scan_dt.isoformat(), "expires_utc": exp.isoformat(),
                     "created_msk": scan_dt.astimezone(msk).strftime("%d.%m %H:%M"),
                     "expires_msk": exp.astimezone(msk).strftime("%d.%m %H:%M"),
                     "zone_low": t["zone_low"], "zone_high": t["zone_high"],
                     "stop": t["stop"], "target1": t["target1"], "target2": t["target2"],
                     "rr": round(t["rr"], 2), "last_price": r["price"], "in_zone": t["in_zone"]}
    json.dump(reg, open(reg_path, "w"), ensure_ascii=False, indent=1)
    json.dump(current, open(STATE, "w"), ensure_ascii=False)
    print(json.dumps({"tracked": len(current), "changes": changes}, ensure_ascii=False))

if __name__ == "__main__":
    main()

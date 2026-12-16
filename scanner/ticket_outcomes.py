#!/usr/bin/env python3
"""Честный учёт исходов билетов: fill, стоп/цель, MFE/MAE в R.
Путь цены — дневные свечи Binance с даты создания; если в одной свече
достигнуты и стоп, и цель, считаем стоп первым (консервативно)."""
import json, os, sys, datetime, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
REG = os.path.join(BASE, "ticket_registry.json")
OUT = os.path.join(BASE, "ticket_outcomes.json")


def klines(base, start_ms):
    url = (f"https://data-api.binance.vision/api/v3/klines?symbol={base}USDT"
           f"&interval=1d&startTime={start_ms}&limit=60")
    req = urllib.request.Request(url, headers={"User-Agent": "crypto-agent"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def evaluate(base, e):
    created = datetime.datetime.fromisoformat(e["created_utc"])
    expires = datetime.datetime.fromisoformat(e["expires_utc"])
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        k = klines(base, int(created.timestamp() * 1000))
    except Exception as ex:
        return {"base": base, "status": e["status"], "error": str(ex)}
    zone_high, zone_low = e["zone_high"], e["zone_low"]
    stop, t1 = e["stop"], e["target1"]
    entry = (zone_low + zone_high) / 2
    risk = entry - stop
    filled_at = None
    mfe = mae = 0.0
    outcome = "pending"
    for c in k:
        ts = datetime.datetime.fromtimestamp(c[0] / 1000, datetime.timezone.utc)
        hi, lo = float(c[2]), float(c[3])
        if filled_at is None:
            if ts > expires:
                outcome = "expired_unfilled"
                break
            if lo <= zone_high:  # лимит у верхней границы исполнился
                filled_at = ts.isoformat()
                entry = zone_high
                risk = entry - stop
            else:
                continue
        mfe = max(mfe, (hi - entry) / risk if risk else 0)
        mae = min(mae, (lo - entry) / risk if risk else 0)
        if lo <= stop:
            outcome = "stopped"
            break
        if hi >= t1:
            outcome = "target1"
            break
    else:
        if filled_at is None and now > expires:
            outcome = "expired_unfilled"
        elif filled_at:
            outcome = "open"
    r_net = {"stopped": -1.0, "target1": round((t1 - entry) / risk - 0.1, 2) if risk else 0}.get(outcome)
    return {"base": base, "setup": e.get("setup"), "status": e["status"],
            "created_msk": e.get("created_msk"), "expires_msk": e.get("expires_msk"),
            "filled_at": filled_at, "outcome": outcome, "r_net": r_net,
            "mfe_r": round(mfe, 2), "mae_r": round(mae, 2)}


def main():
    reg = json.load(open(REG)) if os.path.exists(REG) else {}
    rows = [evaluate(b, e) for b, e in reg.items()]
    # прежние планы из append-only журнала: пересозданный билет не
    # стирает исход прежнего, калибровка считает и архив
    hist = os.path.join(BASE, "ticket_history.jsonl")
    seen = {(b, e.get("created_utc")) for b, e in reg.items()}
    if os.path.exists(hist):
        for line in open(hist):
            try:
                h = json.loads(line)
                e = h["ticket"]
            except Exception:
                continue
            if (h["base"], e.get("created_utc")) in seen:
                continue
            seen.add((h["base"], e.get("created_utc")))
            row = evaluate(h["base"], e)
            row["archived"] = True
            row["archive_reason"] = h.get("archive_reason")
            rows.append(row)
    done = [r for r in rows if r.get("r_net") is not None]
    summary = {"tickets": len(rows),
               "filled": sum(1 for r in rows if r.get("filled_at")),
               "expired_unfilled": sum(1 for r in rows if r.get("outcome") == "expired_unfilled"),
               "closed": len(done),
               "expectancy_r": round(sum(r["r_net"] for r in done) / len(done), 3) if done else None,
               "rows": rows}
    json.dump(summary, open(OUT, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

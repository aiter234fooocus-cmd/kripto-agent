#!/usr/bin/env python3
"""Paper-trading и публичная статистика: билеты, исходы, цена молчания.
Paper-счёт: риск 1% на билет, старт $10 000, только исполненные билеты
из реестра, результат в R из ticket_outcomes. Никаких обещаний: пока
закрытых билетов нет, статистика честно пустая."""
import json, os, datetime

BASE = os.path.dirname(os.path.abspath(__file__))


def load(name, default):
    try:
        return json.load(open(os.path.join(BASE, name)))
    except Exception:
        return default


def main():
    outcomes = load("ticket_outcomes.json", {"rows": []})
    silence = load("silence_report.json", {})
    rows = outcomes.get("rows", [])
    closed = [r for r in rows if r.get("r_net") is not None]
    equity = 10000.0
    curve = [equity]
    for r in closed:
        equity *= (1 + 0.01 * r["r_net"])
        curve.append(round(equity, 2))
    wins = [r for r in closed if r["r_net"] > 0]
    stats = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "paper_start_usd": 10000, "paper_equity_usd": round(equity, 2),
        "paper_curve": curve,
        "tickets_total": outcomes.get("tickets", 0),
        "tickets_filled": outcomes.get("filled", 0),
        "tickets_expired_unfilled": outcomes.get("expired_unfilled", 0),
        "tickets_closed": len(closed),
        "win_rate": round(len(wins) / len(closed), 3) if closed else None,
        "expectancy_r": outcomes.get("expectancy_r"),
        "silence_open_rejected": silence.get("open_rejected"),
        "silence_value_pct_vs_btc": silence.get("silence_value_pct_vs_btc"),
        "missed_moves_top": (silence.get("missed_moves_20pct") or [])[:5],
        "note": "Статистика молодая: закрытых билетов пока нет, цифры появятся по журналу, а не по обещаниям.",
    }
    json.dump(stats, open(os.path.join(BASE, "public_stats.json"), "w"),
              ensure_ascii=False, indent=1)
    print(json.dumps(stats, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

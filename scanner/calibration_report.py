#!/usr/bin/env python3
"""Калибровочный отчёт: что журналы уже могут сказать о порогах.
Веса автоматически НЕ меняются: отчёт только предлагает, решение за цифрами
при достаточной выборке (минимум 20 закрытых билетов / 20 отклонённых)."""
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
    report = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "tickets_total": outcomes.get("tickets", 0),
        "tickets_filled": outcomes.get("filled", 0),
        "tickets_closed": len(closed),
        "expectancy_r": outcomes.get("expectancy_r"),
        "silence_evaluated": silence.get("evaluated", 0),
        "silence_value_pct_vs_btc": silence.get("silence_value_pct_vs_btc"),
        "ready_to_calibrate": len(closed) >= 20 and (silence.get("evaluated") or 0) >= 20,
        "verdict": ("выборки достаточно для калибровки порогов"
                    if len(closed) >= 20 else
                    f"калибровать рано: закрытых билетов {len(closed)} из 20, "
                    f"оценённых отклонённых {silence.get('evaluated', 0)} из 20; "
                    "пороги не трогаем, копим журнал"),
    }
    json.dump(report, open(os.path.join(BASE, "calibration_report.json"), "w"),
              ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

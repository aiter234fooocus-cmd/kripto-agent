#!/usr/bin/env python3
"""Единый конвейер крипто-агента: скан -> календарь разлоков -> исходы
билетов -> цена молчания -> публичная статистика -> калибровка ->
ончейн-потоки -> локальная публикация Mini App.
Каждый шаг с результатом и временем, падение шага не роняет остальные."""
import subprocess, sys, os, json, datetime, time

BASE = os.path.dirname(os.path.abspath(__file__))
STEPS = [
    ("scanner", ["scanner.py", "--journal"]),
    ("unlock_calendar", ["unlock_calendar.py"]),
    ("ticket_outcomes", ["ticket_outcomes.py"]),
    ("pump_journal", ["pump_journal.py"]),
    ("silence_tracker", ["silence_tracker.py"]),
    ("public_stats", ["public_stats.py"]),
    ("calibration", ["calibration_report.py"]),
    ("exchange_flow", ["exchange_flow.py"]),
    ("publish_local", ["publish_mini_app.py"]),
]


def main():
    report = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(), "steps": []}
    for name, args in STEPS:
        t0 = time.time()
        try:
            r = subprocess.run([sys.executable, os.path.join(BASE, args[0])] + args[1:],
                               capture_output=True, text=True, timeout=600)
            ok = r.returncode == 0
            out = (r.stdout if ok else (r.stderr or r.stdout)) or ""
            tail = out.strip().splitlines()[-1][:160] if out.strip() else ""
        except Exception as e:
            ok, tail = False, str(e)[:160]
        report["steps"].append({"step": name, "ok": ok,
                                "seconds": round(time.time() - t0, 1), "tail": tail})
        print(f"{'OK ' if ok else 'FAIL'} {name} {round(time.time()-t0,1)}s {tail}")
    json.dump(report, open(os.path.join(BASE, "pipeline_report.json"), "w"),
              ensure_ascii=False, indent=1)
    failed = [s["step"] for s in report["steps"] if not s["ok"]]
    print("FAILED:", failed if failed else "none")


if __name__ == "__main__":
    main()

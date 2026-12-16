#!/usr/bin/env python3
"""Ончейн-потоки бирж v1: крупные стейблкоин-переводы на/из известных
горячих кошельков бирж в Ethereum через Blockscout без ключей.
Ввод стейблов на биржу = потенциальный сухой порох для покупок,
вывод = уход в холодное хранение. Это аналог Arkham в миниатюре:
только публичные адреса, только крупные суммы, честная оговорка,
что внутренние перемещения биржи шумят."""
import json, os, datetime, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "exchange_flow.json")
WALLETS = {
    "Binance": "0x28C6c06298d514db089934071355E5743bf21d60",
    "Binance 2": "0xF977814e90dA44bFA03b6295A0616a897441aceC",
    "Binance 3": "0x3f5CE5FBFe3E9af3971dD833D26bA9b5C936f0bE",
    "OKX": "0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640",
    "Bybit": "0x0d0707963951E4f99054C58749763F7686cc29DC",
}
STABLES = {"USDT", "USDC", "DAI", "FDUSD"}


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def main():
    result = {}
    for name, addr in WALLETS.items():
        try:
            d = fetch(f"https://eth.blockscout.com/api/v2/addresses/{addr}/token-transfers?type=ERC-20")
        except Exception as e:
            result[name] = {"error": str(e)[:80]}
            continue
        inflow = outflow = 0.0
        big = []
        for it in d.get("items", []):
            tok = (it.get("token") or {}).get("symbol", "")
            if tok not in STABLES:
                continue
            total = it.get("total") or {}
            try:
                val = int(total.get("value", 0)) / (10 ** int(total.get("decimals", 6)))
            except Exception:
                continue
            if val < 10_000:
                continue
            to = ((it.get("to") or {}).get("hash") or "").lower()
            frm = ((it.get("from") or {}).get("hash") or "").lower()
            known = {a.lower() for a in WALLETS.values()}
            if to in known and frm in known:
                continue  # внутреннее перемещение биржи, не сигнал
            if val >= 50_000_000:
                continue  # сотни миллионов одним переводом — казначейство биржи
            if to == addr.lower():
                inflow += val
                direction = "in"
            else:
                outflow += val
                direction = "out"
            big.append({"token": tok, "usd": round(val), "dir": direction,
                        "ts": it.get("timestamp")})
        result[name] = {"stable_inflow_usd": round(inflow),
                        "stable_outflow_usd": round(outflow),
                        "net_usd": round(inflow - outflow),
                        "big_transfers": big[:10]}
    # Tron USDT: публичный кошелёк Binance Tron
    try:
        addr = "TXLAQ63Xg1NAzckPwKHvzw7CSEmLMEqcdj"
        d = fetch(f"https://api.trongrid.io/v1/accounts/{addr}/transactions/trc20?limit=50&contract_address=TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t")
        inflow = outflow = 0.0; big = []
        for it in d.get("data", []):
            val = int(it.get("value", 0)) / 1e6
            if val < 10_000:
                continue
            if it.get("to") == addr:
                inflow += val; direction = "in"
            else:
                outflow += val; direction = "out"
            big.append({"token": "USDT", "usd": round(val), "dir": direction, "ts": it.get("block_timestamp")})
        result["Binance Tron"] = {"stable_inflow_usd": round(inflow), "stable_outflow_usd": round(outflow),
                                  "net_usd": round(inflow - outflow), "big_transfers": big[:10]}
    except Exception as e:
        result["Binance Tron"] = {"error": str(e)[:80]}
    out = {"ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
           "wallets": result,
           "note": "крупные стейбл-переводы $10k+ по публичным горячим кошелькам Ethereum; внутренние перемещения бирж шумят"}
    json.dump(out, open(OUT, "w"), ensure_ascii=False, indent=1)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

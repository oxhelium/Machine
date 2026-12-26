#!/usr/bin/env python3
"""Redacted, read-only DeepX testnet schema snapshot. Never loads a private key."""
import json, os, sys
from pathlib import Path
from dotenv import load_dotenv
import deepx_sdk as dx

load_dotenv()
NET=os.getenv("NET","testnet")
SUBACCOUNT=os.getenv("SUBACCOUNT","").strip()
WALLET=os.getenv("WALLET_ADDRESS","").strip()

def scrub(value):
    if isinstance(value,dict):
        return {k: ("[REDACTED]" if any(x in str(k).lower() for x in ("privatekey","secret","signature","authorization","token")) else scrub(v)) for k,v in value.items()}
    if isinstance(value,list):
        return [scrub(x) for x in value]
    if isinstance(value,str):
        for secret in (SUBACCOUNT,WALLET):
            if secret: value=value.replace(secret,"[ADDRESS]")
    return value

def main():
    if not SUBACCOUNT:
        print("Set SUBACCOUNT in local .env first.",file=sys.stderr); return 2
    api=dx.ApiClient(net=NET,timeout=12)
    report={"network":NET,"sdk_version":dx.__version__,"sections":{}}
    calls={
      "portfolio":lambda:api.v1.account.subaccount_portfolio(address=SUBACCOUNT),
      "positions_all":lambda:api.v1.account.subaccount_perp_positions(address=SUBACCOUNT),
      "open_orders_all":lambda:api.v1.account.subaccount_perp_open_orders(address=SUBACCOUNT),
      "trades_recent":lambda:api.v1.account.subaccount_perp_trades(address=SUBACCOUNT,limit=5),
    }
    if WALLET:
      calls["wallet_quota"]=lambda:api.v1.account.wallet_quota(address=WALLET)
      calls["quota_summary"]=lambda:api.v1.account.quota_summary(wallet=WALLET)
    for symbol in ("BTC","ETH","SOL","DOGE","HYPE","SUI","ZEC","GOLD"):
      calls["market_"+symbol]=lambda symbol=symbol:api.v1.perp.market(symbol=symbol)
    for name,fn in calls.items():
      try: report["sections"][name]={"ok":True,"data":scrub(fn())}
      except Exception as exc: report["sections"][name]={"ok":False,"error_type":type(exc).__name__,"error":str(scrub(str(exc)))[:500]}
    rendered=json.dumps(report,indent=2,default=str)
    Path("deepx_testnet_snapshot.json").write_text(rendered+"\n")
    print(rendered)
    print("Saved deepx_testnet_snapshot.json",file=sys.stderr)
    return 0

if __name__=="__main__":
    raise SystemExit(main())

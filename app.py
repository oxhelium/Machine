from __future__ import annotations
import asyncio, logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from engine import MachineEngine
from config import SYMBOLS, MANUAL_RANGES, settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
engine = MachineEngine()

@asynccontextmanager
async def lifespan(app: FastAPI):
    await engine.start()
    yield
    await engine.stop()

app = FastAPI(title="Machine — DeepX Market Maker", version="0.1.0", lifespan=lifespan)

class PairControl(BaseModel):
    enabled: bool
class RangeControl(BaseModel):
    low: int = Field(ge=1000)
    high: int = Field(ge=1000)

@app.get("/healthz")
async def healthz():
    return {
        "status": "ok",
        "deepx_connected": engine.async_chain is not None,
        "live_trading": engine.live,
        "startup_reconciled": engine.startup_reconciled,
        "network": settings.net,
    }

@app.get("/")
async def dashboard():
    from pathlib import Path
    return FileResponse(Path(__file__).with_name("index.html"), media_type="text/html")

@app.get("/sani.png", include_in_schema=False)
async def account_watermark_image():
    from pathlib import Path
    image_path = Path(__file__).with_name("sani.png")
    if not image_path.is_file():
        raise HTTPException(404, "Account watermark image not found")
    return FileResponse(image_path, media_type="image/png", headers={"Cache-Control":"public, max-age=3600"})

@app.get("/Mon-Majhi-Khobordar.mp3", include_in_schema=False)
async def header_music():
    from pathlib import Path
    audio_path = Path(__file__).with_name("Mon-Majhi-Khobordar.mp3")
    if not audio_path.is_file():
        raise HTTPException(404, "Header music file not found")
    return FileResponse(
        audio_path,
        media_type="audio/mpeg",
        headers={"Cache-Control": "public, max-age=86400", "Accept-Ranges": "bytes"},
    )

@app.get("/12219512.png", include_in_schema=False)
async def brand_image():
    from pathlib import Path
    image_path = Path(__file__).with_name("12219512.png")
    if not image_path.is_file():
        raise HTTPException(404, "Brand image not found")
    return FileResponse(image_path, media_type="image/png", headers={"Cache-Control":"public, max-age=86400"})

@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    from pathlib import Path
    image_path = Path(__file__).with_name("12219512.png")
    if not image_path.is_file():
        raise HTTPException(404, "Favicon not found")
    return FileResponse(image_path, media_type="image/png", headers={"Cache-Control":"public, max-age=86400"})

@app.get("/api/state")
async def state():
    return {
        "wallet": engine.wallet or "Not connected",
        "subaccount": settings.subaccount[:8] + "…" if settings.subaccount else "Not configured",
        "equity": str(engine.equity) if engine.equity is not None else None,
        "quota": engine.quota,
        "total_volume": str(engine.total_volume),
        "mode": engine.effective_mode() if engine.equity is not None else "WAITING",
        "live_trading": engine.live,
        "deepx_connected": engine.async_chain is not None,
        "startup_reconciled": engine.startup_reconciled,
        "worker_count": sum(1 for task in engine.workers.values() if not task.done()),
        "pairs": {s: {"enabled":engine.enabled[s], **engine.status[s]} for s in SYMBOLS},
        "logs": list(reversed(engine.logs[-50:])),
        "ranges": [{"low":a,"high":b} for a,b in MANUAL_RANGES],
        "selected_range":{"low":int(engine.range_min),"high":int(engine.range_max)},
    }

@app.post("/api/pairs/{symbol}")
async def pair_control(symbol: str, body: PairControl):
    try: await engine.set_pair(symbol, body.enabled)
    except ValueError as e: raise HTTPException(400,str(e))
    return {"ok":True}

@app.post("/api/range")
async def range_control(body: RangeControl):
    try: await engine.set_range(body.low,body.high)
    except ValueError as e: raise HTTPException(400,str(e))
    return {"ok":True}

PAGE = r"""
<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Machine | DeepX Market Maker</title>
<style>
:root{color-scheme:dark;font-family:Inter,system-ui,sans-serif;background:#080d18;color:#e7edf8}
*{box-sizing:border-box}body{margin:0;padding:18px;max-width:1200px;margin:auto}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px}
h1{font-size:24px;margin:0}small,.muted{color:#8b9ab3}.pill{border:1px solid #26344c;border-radius:30px;padding:6px 10px;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.card{background:#111a2a;border:1px solid #243149;border-radius:14px;padding:14px;min-width:0}
.metric{font-size:22px;font-weight:700;margin-top:8px;overflow-wrap:anywhere}.label{font-size:12px;color:#94a3ba}
.controls{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:12px 0}
select,button{background:#1a2940;color:#e7edf8;border:1px solid #344660;border-radius:8px;padding:9px}
button{cursor:pointer}button:hover{background:#263a58}.pairs{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.pair{display:flex;justify-content:space-between;align-items:center}.switch{accent-color:#34d399}
.logbox{height:260px;overflow:auto;background:#080e19;border:1px solid #243149;border-radius:10px;padding:10px;font:12px ui-monospace,monospace}
.log{padding:4px 0;border-bottom:1px solid #172235;overflow-wrap:anywhere}.activity-chip{display:inline-block;margin:3px;padding:5px 7px;border:1px solid currentColor;border-radius:7px;font-size:11px}.activity-chip.open{color:#22c55e}.activity-chip.close{color:#3b82f6}.activity-chip.modify{color:#eab308}.activity-chip.error{color:#ef4444}.ERROR{color:#fb7185}.WARNING{color:#fbbf24}.INFO{color:#7dd3fc}
@media(max-width:760px){.grid{grid-template-columns:repeat(2,1fr)}.pairs{grid-template-columns:repeat(2,1fr)}}
</style></head><body>
<header><div><h1>Machine <span class="muted">/ DeepX</span></h1><small>Independent market workers</small></div><span id="mode" class="pill">CONNECTING</span></header>
<section class="grid">
<div class="card"><div class="label">Wallet</div><div id="wallet" class="metric" style="font-size:13px">—</div></div>
<div class="card"><div class="label">Account Equity (USDC)</div><div id="equity" class="metric">—</div></div>
<div class="card"><div class="label">Quota</div><div id="quota" class="metric">—</div></div>
<div class="card"><div class="label">Trading Mode</div><div id="live" class="metric">—</div></div>
<div class="card"><div class="label">Total Volume</div><div id="total" class="metric">—</div></div>
<div class="card"><div class="label">Live Activity</div><div id="live-activity" class="metric">Waiting for coin activity…</div></div>
<div class="card"><div class="label">Subaccount</div><div id="sub" class="metric" style="font-size:13px">—</div></div>
<div class="card"><div class="label">Active Workers</div><div id="workers" class="metric">0 / 8</div></div>
</section>
<section class="card" style="margin-top:12px"><b>Market controls</b><div id="pairs" class="pairs" style="margin-top:12px"></div>
<div class="controls"><label class="label">Order notional range</label><select id="range"></select><button onclick="saveRange()">Save range</button><span id="range-note" class="muted"></span></div>
<small>Below $500 equity, automatic rules override manual controls. Disabling a pair stops new entries; any existing position still requires exit management.</small></section>
<section class="card" style="margin-top:12px"><div style="display:flex;justify-content:space-between"><b>Latest logs</b><small>Last 50 · scrollable</small></div><div id="logs" class="logbox" style="margin-top:10px"></div></section>
<script>
const symbols=["BTC","ETH","SOL","DOGE","HYPE","SUI","ZEC","GOLD"];
async function api(path,body){const r=await fetch(path,{method:body?"POST":"GET",headers:{"Content-Type":"application/json"},body:body?JSON.stringify(body):undefined});if(!r.ok)throw new Error(await r.text());return r.json()}
function renderLiveActivity(logs){
 const root=document.getElementById("live-activity");root.replaceChildren();
 const latest=new Map();
 for(const item of (logs||[])){
  const symbol=String(item.symbol||"").toUpperCase(),event=item.event||"";
  const kind=event==="Open"?"open":event==="Close"?"close":event==="Modify"?"modify":(event==="Error"||item.level==="ERROR")?"error":"";
  if(symbol&&symbol!=="SYSTEM"&&kind&&!latest.has(symbol))latest.set(symbol,{kind,time:item.time||""});
 }
 if(!latest.size){root.textContent="Waiting for coin activity…";return}
 for(const [symbol,item] of latest){const chip=document.createElement("span");chip.className="activity-chip "+item.kind;chip.textContent=symbol+" · "+item.kind.toUpperCase()+(item.time?" · "+item.time:"");root.append(chip)}
}
function renderPairs(data){const el=document.getElementById("pairs");el.innerHTML="";for(const s of symbols){const p=data.pairs[s];const d=document.createElement("div");d.className="card pair";d.innerHTML='<div><b>'+s+'</b><div class="label">'+(p.state||"—")+'</div></div>';const c=document.createElement("input");c.type="checkbox";c.className="switch";c.checked=p.enabled;c.disabled=data.mode==="LOW";c.onchange=()=>api("/api/pairs/"+s,{enabled:c.checked}).catch(alert);d.appendChild(c);el.appendChild(d)}}
function renderRange(data){const el=document.getElementById("range");if(!el.options.length){for(const r of data.ranges){const o=document.createElement("option");o.value=r.low+"-"+r.high;o.textContent=r.low+" – "+r.high+" USDC";el.appendChild(o)}}el.value=data.selected_range.low+"-"+data.selected_range.high;el.disabled=data.mode==="LOW"}
async function saveRange(){const [low,high]=document.getElementById("range").value.split("-").map(Number);try{await api("/api/range",{low,high});document.getElementById("range-note").textContent="Saved";}catch(e){alert(e.message)}}
async function refresh(){try{const d=await api("/api/state");document.getElementById("wallet").textContent=d.wallet;document.getElementById("equity").textContent=d.equity??"Unavailable";document.getElementById("quota").textContent=JSON.stringify(d.quota);document.getElementById("live").textContent=d.live_trading?"LIVE":"DISABLED";document.getElementById("total").textContent=d.total_volume;renderLiveActivity(d.logs);document.getElementById("sub").textContent=d.subaccount;document.getElementById("mode").textContent=d.mode+" EQUITY MODE";document.getElementById("workers").textContent=Object.values(d.pairs).filter(p=>p.state!=="starting"&&p.state!=="not_configured").length+" / 8";renderPairs(d);renderRange(d);document.getElementById("logs").innerHTML=d.logs.map(x=>'<div class="log '+x.level+'">'+x.time+' | '+x.level+' | '+x.symbol+' | '+x.message.replaceAll("<","&lt;")+'</div>').join("")}catch(e){console.error(e)}}
refresh();setInterval(refresh,2000);
</script></body></html>
"""

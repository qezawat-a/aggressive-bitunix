"""Vercel-deployable status dashboard.

This is intentionally *not* the trading engine. Vercel functions are
short-lived, so the REST polling loop and the WebSocket monitor cannot live
here. The engine runs as a long-lived worker (Termux, VPS, Railway, ...) and
this dashboard reports its configuration and, optionally, the worker's status
through ``ENGINE_STATUS_URL``.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from config import Config

app = FastAPI(title="Bitunix Futures Agent Dashboard", version="1.0.0")


def _public_config() -> dict[str, Any]:
    cfg = Config.from_env()
    return {
        "dry_run": cfg.dry_run,
        "paper_mode": cfg.is_paper,
        "margin_coin": cfg.margin_coin,
        "margin_mode": cfg.margin_mode,
        "max_spread_bps": str(cfg.max_spread_bps),
        "balance_buffer": str(cfg.balance_buffer),
        "rest_base_url": cfg.rest_base_url,
        "public_ws_url": cfg.public_ws_url,
        "private_ws_url": cfg.private_ws_url,
    }


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "bitunix-dashboard",
        "engine": "separate-worker",
    }


@app.get("/api/config")
async def config() -> dict[str, Any]:
    return _public_config()


@app.get("/api/engine")
async def engine_status() -> JSONResponse:
    url = os.getenv("ENGINE_STATUS_URL", "").strip()
    if not url:
        return JSONResponse(
            {
                "connected": False,
                "reason": "ENGINE_STATUS_URL is not set",
            }
        )
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(url)
        try:
            payload: Any = response.json()
        except ValueError:
            payload = response.text[:1000]
        return JSONResponse(
            {
                "connected": response.status_code == 200,
                "status_code": response.status_code,
                "payload": payload,
            }
        )
    except Exception as exc:  # never leak credentials; just the error text
        return JSONResponse({"connected": False, "error": str(exc)})


def _page(cfg: dict[str, Any]) -> str:
    mode = "DRY RUN" if cfg["dry_run"] else "LIVE ORDERS"
    tone = "warn" if cfg["dry_run"] else "bad"
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Bitunix Futures Agent</title>
  <style>
    :root {{ color-scheme: dark; }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
      background: #0b0d10; color: #e6e9ef; line-height: 1.5;
    }}
    main {{ max-width: 860px; margin: 0 auto; padding: 32px 18px 64px; }}
    h1 {{ font-size: 1.6rem; margin: 0 0 4px; }}
    p.sub {{ color: #8b93a1; margin: 0 0 24px; }}
    .badge {{
      display: inline-block; padding: 4px 10px; border-radius: 999px;
      font-size: .78rem; font-weight: 700; letter-spacing: .04em;
      background: {"#3a2c0b" if tone == "warn" else "#3a0b0b"};
      color: {"#f5c451" if tone == "warn" else "#ff7b72"};
      border: 1px solid {"#6b5214" if tone == "warn" else "#6b1414"};
    }}
    .grid {{ display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); }}
    .card {{
      background: #13161b; border: 1px solid #242a33; border-radius: 12px;
      padding: 16px 18px;
    }}
    .card h2 {{ margin: 0 0 10px; font-size: .85rem; text-transform: uppercase;
      letter-spacing: .08em; color: #8b93a1; }}
    .row {{ display: flex; justify-content: space-between; gap: 16px; padding: 4px 0;
      border-bottom: 1px dashed #222831; font-size: .92rem; }}
    .row:last-child {{ border-bottom: 0; }}
    .k {{ color: #8b93a1; }}
    .v {{ text-align: right; word-break: break-all; }}
    code {{ background: #1b2028; padding: 2px 6px; border-radius: 5px; font-size: .86em; }}
    a {{ color: #7ab7ff; }}
    .note {{ margin-top: 18px; color: #8b93a1; font-size: .9rem; }}
    .ok {{ color: #56d364; }} .bad {{ color: #ff7b72; }}
    footer {{ margin-top: 36px; color: #5e6673; font-size: .8rem; }}
  </style>
</head>
<body>
<main>
  <h1>Bitunix Futures Agent</h1>
  <p class="sub">Vercel dashboard only. The trading worker runs elsewhere.</p>
  <span class="badge">{mode}</span>

  <div class="grid" style="margin-top:22px">
    <section class="card">
      <h2>Runtime configuration</h2>
      <div class="row"><span class="k">Margin coin</span><span class="v">{cfg["margin_coin"]}</span></div>
      <div class="row"><span class="k">Margin mode</span><span class="v">{cfg["margin_mode"]}</span></div>
      <div class="row"><span class="k">Max spread</span><span class="v">{cfg["max_spread_bps"]} bps</span></div>
      <div class="row"><span class="k">Balance buffer</span><span class="v">{cfg["balance_buffer"]}</span></div>
      <div class="row"><span class="k">Credentials</span><span class="v">{"paper (none)" if cfg["paper_mode"] else "configured"}</span></div>
    </section>

    <section class="card">
      <h2>Engine</h2>
      <div class="row"><span class="k">Status</span><span class="v" id="engine">checking…</span></div>
      <div class="row"><span class="k">Dashboard</span><span class="v ok">online</span></div>
      <div class="row"><span class="k">Orders from Vercel</span><span class="v bad">never</span></div>
      <p class="note">Set <code>ENGINE_STATUS_URL</code> to the worker's status endpoint to report it here.</p>
    </section>

    <section class="card">
      <h2>Endpoints</h2>
      <div class="row"><span class="k">REST</span><span class="v">{cfg["rest_base_url"]}</span></div>
      <div class="row"><span class="k">Public WS</span><span class="v">{cfg["public_ws_url"]}</span></div>
      <div class="row"><span class="k">Private WS</span><span class="v">{cfg["private_ws_url"]}</span></div>
    </section>

    <section class="card">
      <h2>Dashboard API</h2>
      <div class="row"><span class="k"><a href="/api/health">/api/health</a></span><span class="v">liveness</span></div>
      <div class="row"><span class="k"><a href="/api/config">/api/config</a></span><span class="v">safe config</span></div>
      <div class="row"><span class="k"><a href="/api/engine">/api/engine</a></span><span class="v">worker status</span></div>
    </section>
  </div>

  <p class="note">
    This deployment has no exchange keys and cannot place orders. To run the bot,
    start the worker process on a machine that stays online:
    <code>python main.py</code>.
  </p>

  <footer>Bitunix Futures Agent · dashboard-only deployment</footer>
</main>
<script>
  fetch('/api/engine').then(r => r.json()).then(d => {{
    const el = document.getElementById('engine');
    if (d.connected) {{ el.textContent = 'connected'; el.className = 'v ok'; }}
    else {{ el.textContent = d.reason || d.error || 'not connected'; el.className = 'v bad'; }}
  }}).catch(() => {{ document.getElementById('engine').textContent = 'unknown'; }});
</script>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    return HTMLResponse(_page(_public_config()))

#!/usr/bin/env python3
import os
import json
import sqlite3
from datetime import datetime, timezone, timedelta
from flask import Flask, request, jsonify, g

DB_PATH = os.getenv("WATCH_DB", "/data/watch.db")
API_TOKEN = os.getenv("WATCH_API_TOKEN", "change-me")

app = Flask(__name__)


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_=None):
    c = g.pop("db", None)
    if c:
        c.close()


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reports (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          device_id TEXT NOT NULL,
          ts TEXT NOT NULL,
          payload TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS latest (
          device_id TEXT PRIMARY KEY,
          ts TEXT NOT NULL,
          payload TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS commands (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          device_id TEXT NOT NULL,
          action TEXT NOT NULL,
          status TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          result TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS token_snapshots (
          device_id TEXT NOT NULL,
          session_key TEXT NOT NULL,
          model TEXT NOT NULL,
          input_tokens INTEGER NOT NULL,
          output_tokens INTEGER NOT NULL,
          total_tokens INTEGER NOT NULL,
          last_seen_ts TEXT NOT NULL,
          PRIMARY KEY (device_id, session_key)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS token_usage (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          device_id TEXT NOT NULL,
          model TEXT NOT NULL,
          ts TEXT NOT NULL,
          input_delta INTEGER NOT NULL,
          output_delta INTEGER NOT NULL,
          total_delta INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS model_pricing (
          model TEXT PRIMARY KEY,
          input_per_1k REAL NOT NULL DEFAULT 0,
          output_per_1k REAL NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def require_token():
    token = request.headers.get("X-Watch-Token", "")
    return token == API_TOKEN


def _safe_iso(ts: str):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return datetime.now(timezone.utc)


def process_token_usage(device_id: str, ts: str, body: dict):
    oc = body.get("openclaw") or {}
    recents = oc.get("sessionsRecent") or []
    if not isinstance(recents, list):
        return

    conn = db()
    for s in recents:
        if not isinstance(s, dict):
            continue
        key = (s.get("key") or s.get("sessionId") or "").strip()
        if not key:
            continue
        model = (s.get("model") or "unknown").strip()
        in_tok = int(s.get("inputTokens") or 0)
        out_tok = int(s.get("outputTokens") or 0)
        total = int(s.get("totalTokens") or 0)

        prev = conn.execute(
            "SELECT input_tokens, output_tokens, total_tokens FROM token_snapshots WHERE device_id=? AND session_key=?",
            (device_id, key),
        ).fetchone()

        if prev:
            di = in_tok - int(prev["input_tokens"])
            do = out_tok - int(prev["output_tokens"])
            dt = total - int(prev["total_tokens"])
            if di >= 0 and do >= 0 and dt >= 0 and (di or do or dt):
                conn.execute(
                    "INSERT INTO token_usage(device_id, model, ts, input_delta, output_delta, total_delta) VALUES(?,?,?,?,?,?)",
                    (device_id, model, ts, di, do, dt),
                )

            conn.execute(
                "UPDATE token_snapshots SET model=?, input_tokens=?, output_tokens=?, total_tokens=?, last_seen_ts=? WHERE device_id=? AND session_key=?",
                (model, in_tok, out_tok, total, ts, device_id, key),
            )
        else:
            # 首次出现只建快照，不把历史总量算进当日消耗
            conn.execute(
                "INSERT INTO token_snapshots(device_id, session_key, model, input_tokens, output_tokens, total_tokens, last_seen_ts) VALUES(?,?,?,?,?,?,?)",
                (device_id, key, model, in_tok, out_tok, total, ts),
            )


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "time": now_iso()})


@app.post("/api/report")
def report():
    if not require_token():
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    body = request.get_json(silent=True) or {}
    device_id = body.get("deviceId")
    if not device_id:
        return jsonify({"ok": False, "error": "deviceId required"}), 400

    ts = body.get("timestamp") or now_iso()
    payload = json.dumps(body, ensure_ascii=False)

    conn = db()
    conn.execute("INSERT INTO reports(device_id, ts, payload) VALUES(?,?,?)", (device_id, ts, payload))
    conn.execute(
        "INSERT INTO latest(device_id, ts, payload) VALUES(?,?,?) ON CONFLICT(device_id) DO UPDATE SET ts=excluded.ts,payload=excluded.payload",
        (device_id, ts, payload),
    )
    process_token_usage(device_id, ts, body)
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/devices")
def devices():
    rows = db().execute("SELECT device_id, ts, payload FROM latest ORDER BY ts DESC").fetchall()
    out = []
    for r in rows:
        payload = json.loads(r["payload"])
        out.append({"deviceId": r["device_id"], "timestamp": r["ts"], "data": payload})
    return jsonify({"ok": True, "devices": out})


@app.post("/api/command/restart")
def command_restart():
    if not require_token():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    device_id = body.get("deviceId")
    if not device_id:
        return jsonify({"ok": False, "error": "deviceId required"}), 400

    conn = db()
    # 防止堆叠重复重启
    pending = conn.execute(
        "SELECT id FROM commands WHERE device_id=? AND action='restart_gateway' AND status IN ('pending','running') ORDER BY id DESC LIMIT 1",
        (device_id,),
    ).fetchone()
    if pending:
        return jsonify({"ok": True, "queued": False, "commandId": pending["id"], "message": "already pending"})

    ts = now_iso()
    cur = conn.execute(
        "INSERT INTO commands(device_id, action, status, created_at, updated_at, result) VALUES(?,?,?,?,?,?)",
        (device_id, "restart_gateway", "pending", ts, ts, ""),
    )
    conn.commit()
    return jsonify({"ok": True, "queued": True, "commandId": cur.lastrowid})


@app.get("/api/commands/next")
def command_next():
    # 给 collector 拉取命令，token 走 header 或 query
    token = request.headers.get("X-Watch-Token", "") or request.args.get("token", "")
    if token != API_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    device_id = request.args.get("deviceId", "")
    if not device_id:
        return jsonify({"ok": False, "error": "deviceId required"}), 400

    conn = db()
    row = conn.execute(
        "SELECT * FROM commands WHERE device_id=? AND status='pending' ORDER BY id ASC LIMIT 1",
        (device_id,),
    ).fetchone()
    if not row:
        return jsonify({"ok": True, "command": None})

    conn.execute("UPDATE commands SET status='running', updated_at=? WHERE id=?", (now_iso(), row["id"]))
    conn.commit()
    return jsonify({"ok": True, "command": {"id": row["id"], "action": row["action"]}})


@app.post("/api/commands/<int:cmd_id>/result")
def command_result(cmd_id: int):
    if not require_token():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    status = body.get("status", "done")
    result = body.get("result", "")
    if status not in ("done", "failed"):
        status = "done"

    conn = db()
    conn.execute(
        "UPDATE commands SET status=?, result=?, updated_at=? WHERE id=?",
        (status, (result or "")[:8000], now_iso(), cmd_id),
    )
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/commands/latest")
def command_latest():
    device_id = request.args.get("deviceId", "")
    if not device_id:
        return jsonify({"ok": True, "command": None})
    row = db().execute(
        "SELECT id, action, status, created_at, updated_at, result FROM commands WHERE device_id=? ORDER BY id DESC LIMIT 1",
        (device_id,),
    ).fetchone()
    if not row:
        return jsonify({"ok": True, "command": None})
    return jsonify({"ok": True, "command": dict(row)})


@app.get("/api/pricing")
def pricing_get():
    rows = db().execute("SELECT model, input_per_1k, output_per_1k, updated_at FROM model_pricing ORDER BY model ASC").fetchall()
    return jsonify({"ok": True, "items": [dict(r) for r in rows]})


@app.post("/api/pricing")
def pricing_set():
    if not require_token():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    if not isinstance(items, list):
        return jsonify({"ok": False, "error": "items must be list"}), 400
    conn = db()
    for it in items:
        model = str(it.get("model", "")).strip()
        if not model:
            continue
        inp = float(it.get("input_per_1k") or 0)
        outp = float(it.get("output_per_1k") or 0)
        conn.execute(
            "INSERT INTO model_pricing(model, input_per_1k, output_per_1k, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(model) DO UPDATE SET input_per_1k=excluded.input_per_1k, output_per_1k=excluded.output_per_1k, updated_at=excluded.updated_at",
            (model, inp, outp, now_iso()),
        )
    conn.commit()
    return jsonify({"ok": True})


@app.get("/api/tokens/summary")
def token_summary():
    # 按浏览器本地日期聚合（传 tzOffsetMinutes 和 date=YYYY-MM-DD）
    date_str = request.args.get("date", "")
    try:
        tz_offset = int(request.args.get("tzOffsetMinutes", "0"))
    except Exception:
        tz_offset = 0
    device_id = request.args.get("deviceId", "")

    if not date_str:
        local_now = datetime.now()
        date_str = local_now.strftime("%Y-%m-%d")
    try:
        local_start = datetime.fromisoformat(date_str + "T00:00:00")
    except Exception:
        return jsonify({"ok": False, "error": "invalid date"}), 400

    offset = timedelta(minutes=tz_offset)
    utc_start = (local_start + offset).replace(tzinfo=timezone.utc)
    utc_end = utc_start + timedelta(days=1)

    q = (
        "SELECT model, SUM(input_delta) AS input_tokens, SUM(output_delta) AS output_tokens, SUM(total_delta) AS total_tokens "
        "FROM token_usage WHERE ts>=? AND ts<? "
    )
    params = [utc_start.isoformat(), utc_end.isoformat()]
    if device_id:
        q += " AND device_id=?"
        params.append(device_id)
    q += " GROUP BY model ORDER BY total_tokens DESC"

    rows = db().execute(q, tuple(params)).fetchall()
    pricing_rows = db().execute("SELECT model, input_per_1k, output_per_1k FROM model_pricing").fetchall()
    pricing = {r["model"]: {"in": float(r["input_per_1k"]), "out": float(r["output_per_1k"])} for r in pricing_rows}

    items = []
    total_usd = 0.0
    for r in rows:
        model = r["model"]
        inp = int(r["input_tokens"] or 0)
        outp = int(r["output_tokens"] or 0)
        pr = pricing.get(model, {"in": 0.0, "out": 0.0})
        usd = (inp / 1000.0) * pr["in"] + (outp / 1000.0) * pr["out"]
        total_usd += usd
        items.append({
            "model": model,
            "input_tokens": inp,
            "output_tokens": outp,
            "total_tokens": int(r["total_tokens"] or 0),
            "input_per_1k": pr["in"],
            "output_per_1k": pr["out"],
            "usd": round(usd, 6),
        })

    return jsonify({
        "ok": True,
        "date": date_str,
        "tzOffsetMinutes": tz_offset,
        "deviceId": device_id,
        "items": items,
        "total_usd": round(total_usd, 6),
    })


@app.get("/")
def index():
    return """
<!doctype html><html><head><meta charset='utf-8'><title>OpenClaw Watch</title>
<style>
:root{--bg:#f6f8fc;--card:#fff;--ok:#12b981;--err:#ef4444;--muted:#6b7280;--line:#e5e7eb;--brand:#2563eb}
*{box-sizing:border-box} body{margin:0;font-family:-apple-system,BlinkMacSystemFont,'Inter','Segoe UI',Arial;background:var(--bg);color:#111827}
.wrap{max-width:1180px;margin:16px auto;padding:0 12px}
.top{display:flex;justify-content:space-between;align-items:center;background:#fff;border-radius:14px;padding:12px 16px;box-shadow:0 2px 10px rgba(0,0,0,.06);gap:8px}
.brand{font-weight:800;letter-spacing:.2px}
.sub{font-size:12px;color:var(--muted)}
.tabs{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.tab{border:1px solid var(--line);background:#eef2f7;padding:6px 12px;border-radius:999px;cursor:pointer;font-size:13px}
.tab.active{background:#10b981;color:#fff;border-color:#10b981}
.btn-danger{border:1px solid #fecaca;background:#fee2e2;color:#991b1b;padding:6px 12px;border-radius:999px;cursor:pointer;font-size:13px}
.card{background:var(--card);border-radius:14px;padding:14px;margin-top:12px;box-shadow:0 2px 10px rgba(0,0,0,.06)}
.row{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.k{font-size:12px;color:var(--muted)}
.v{font-weight:700;margin-top:4px}
.badge{padding:4px 10px;border-radius:999px;font-size:12px}
.badge.ok{background:#dcfce7;color:#166534}.badge.err{background:#fee2e2;color:#991b1b}.badge.warn{background:#fff7ed;color:#9a3412}
.bar{height:10px;background:#eef2f7;border-radius:8px;overflow:hidden}.fill{height:100%}
.errbox{border:1px solid #fecaca;background:#fff5f5;border-radius:10px;padding:10px;margin-top:8px;font-size:12px;color:#7f1d1d;white-space:pre-wrap}
.quick{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
input.price{width:88px;padding:4px 6px;border:1px solid #d1d5db;border-radius:8px;font-size:12px}
.token-table{margin-top:8px;width:100%;border-collapse:separate;border-spacing:0 6px}
.token-table thead th{font-size:11px;color:#475569;text-align:right;padding:0 8px}
.token-table thead th:first-child{text-align:left}
.token-table tbody tr{background:#f8fafc}
.token-table tbody td{padding:7px 8px;border-top:1px solid #e2e8f0;border-bottom:1px solid #e2e8f0;text-align:right;font-variant-numeric:tabular-nums;font-size:13px}
.token-table tbody td:first-child{text-align:left;border-left:1px solid #e2e8f0;border-radius:8px 0 0 8px}
.token-table tbody td:last-child{border-right:1px solid #e2e8f0;border-radius:0 8px 8px 0;font-weight:700}
.model-chip{display:inline-block;padding:3px 8px;border-radius:999px;background:#e0ecff;color:#1d4ed8;font-size:11px;font-weight:700}
.summary-box{margin-top:8px;padding:8px 10px;border:1px solid #dbeafe;background:#eff6ff;border-radius:10px;display:flex;justify-content:space-between;align-items:center}
.help-btn{width:20px;height:20px;border-radius:999px;border:1px solid #cbd5e1;background:#f8fafc;color:#334155;font-size:12px;cursor:pointer;line-height:18px;padding:0}
.help-modal{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;align-items:center;justify-content:center;z-index:99}
.help-card{max-width:520px;background:#fff;border-radius:12px;padding:14px 16px;box-shadow:0 10px 30px rgba(0,0,0,.2)}
.help-title{font-weight:700;margin-bottom:8px}
.help-close{margin-top:10px;padding:6px 12px;border-radius:8px;border:1px solid #e2e8f0;background:#f8fafc;cursor:pointer}
.tour-pop{position:fixed;z-index:120;background:#0f172a;color:#fff;padding:12px 14px;border-radius:10px;max-width:320px;box-shadow:0 8px 24px rgba(0,0,0,.35)}
.tour-pop .t-title{font-weight:700;font-size:13px;margin-bottom:6px}
.tour-pop .t-body{font-size:12px;line-height:1.5;color:#e2e8f0}
.tour-pop .t-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:10px}
.tour-pop button{border:1px solid #334155;background:#1e293b;color:#fff;border-radius:8px;padding:4px 10px;cursor:pointer;font-size:12px}
.tour-pop .primary{background:#2563eb;border-color:#2563eb}
.tour-highlight{outline:3px solid #60a5fa !important;outline-offset:3px;border-radius:10px}
</style>
</head><body><div class='wrap'>
  <div class='top'>
    <div><div class='brand'>🦞 OpenClaw Watch</div><div class='sub'>实时监控面板</div></div>
    <div class='tabs' id='tabs'></div>
  </div>
  <div id='app'></div>
</div>
<div id='helpModal' class='help-modal' onclick='hideHelp()'>
  <div class='help-card' onclick='event.stopPropagation()'>
    <div class='help-title'>功能说明</div>
    <div id='helpBody' class='k' style='font-size:14px;color:#1f2937;line-height:1.6'></div>
    <button class='help-close' onclick='hideHelp()'>知道了</button>
  </div>
</div>
<script>
const API_TOKEN = '""" + API_TOKEN + """';
const DEVICE_LABELS = {
  'mac-mini-openclaw': 'Mac mini',
  'macbook-m1-openclaw': 'MacBook M1',
  'm1-worker': 'MacBook M1',
  'vps-openclaw': 'VPS',
  'vps-edge-us': 'VPS US'
};
let allDevices=[]; let current='mac-mini-openclaw'; let tourBooted=false;
function label(id){ return DEVICE_LABELS[id] || id; }
function pct(v){ return Number.isFinite(v)?Math.max(0,Math.min(100,v)):0; }
function ageSec(ts){ return Math.floor((Date.now()-new Date(ts))/1000); }
function esc(s){ return String(s ?? '').replace(/[&<>"']/g, m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
function modelKey(m){ return btoa(unescape(encodeURIComponent(m))).replace(/=/g,''); }
const HELP_MAP = {
  status: '显示当前设备的 OpenClaw 运行状态、当前模型、默认模型、更新状态与消息通道连通性。',
  truth: '状态真值层用于避免误判离线：同时看 gateway 可达性、延迟、collector 上报年龄与数据更新时间。',
  cron: 'Cron 总览展示任务规模与执行质量：任务总数/启用数、近24小时成功与失败次数。',
  memory: 'Memory 健康用于判断记忆链路是否稳定，重点看 memory sync failed 与 embedding 429 次数。',
  token: '按浏览器本地日期统计当天 token 增量，并按你填写的每千 token 单价估算美元成本。',
  system: '系统资源显示 CPU/内存/磁盘占用，便于判断是否资源瓶颈导致任务异常。',
  device: '设备信息用于区分主机实例（机型、系统、主机名），排查“同名不同机”问题。',
  errors: '错误日志是近10分钟的高优先级错误，已按系统/浏览器/构建分类，便于快速定位。'
};
function titleWithHelp(title,key){
  return `<div style='display:flex;align-items:center;gap:8px'><h3 style='margin:0'>${title}</h3><button class='help-btn' onclick='showHelp("${key}")'>?</button></div>`;
}
function showHelp(key){
  const txt = HELP_MAP[key] || '暂无说明';
  const el = document.getElementById('helpBody');
  if(el) el.textContent = txt;
  const m = document.getElementById('helpModal');
  if(m) m.style.display = 'flex';
}
function hideHelp(){
  const m = document.getElementById('helpModal');
  if(m) m.style.display = 'none';
}

const TOUR_STEPS = [
  {key:'status', title:'OpenClaw 状态', body:'这里看当前在线状态、当前模型、默认模型和消息通道是否正常。'},
  {key:'truth', title:'状态真值层', body:'这里专门防误报离线：看 gateway 可达性、延迟、collector 上报年龄与更新时间。'},
  {key:'cron', title:'Cron 总览', body:'这里看任务规模和执行质量：总数/启用数、近24小时成功和失败。'},
  {key:'memory', title:'记忆健康', body:'这里判断记忆系统是否稳定，重点看“记忆同步失败次数”和“记忆索引限流次数（429）”。'},
  {key:'token', title:'Token / 成本', body:'这里按本地日期统计 token，并按你填写的单价估算美元成本。'}
];
let tourIdx = -1;

function clearTourUI(){
  document.querySelectorAll('.tour-highlight').forEach(el=>el.classList.remove('tour-highlight'));
  const pop = document.getElementById('tourPop');
  if(pop) pop.remove();
}

function renderTourStep(){
  clearTourUI();
  if(tourIdx<0 || tourIdx>=TOUR_STEPS.length){
    localStorage.setItem('watch_tour_done','1');
    return;
  }
  const step = TOUR_STEPS[tourIdx];
  const target = document.querySelector(`[data-tour="${step.key}"]`);
  if(!target){ return; }
  target.classList.add('tour-highlight');
  const r = target.getBoundingClientRect();
  const pop = document.createElement('div');
  pop.id='tourPop';
  pop.className='tour-pop';
  pop.innerHTML = `<div class='t-title'>${step.title}（${tourIdx+1}/${TOUR_STEPS.length}）</div><div class='t-body'>${step.body}</div><div class='t-actions'><button onclick='endTour()'>跳过</button><button class='primary' onclick='nextTour()'>${tourIdx===TOUR_STEPS.length-1?'完成':'下一步'}</button></div>`;
  document.body.appendChild(pop);
  const top = Math.min(window.innerHeight - pop.offsetHeight - 12, Math.max(12, r.top + window.scrollY + r.height + 8));
  const left = Math.min(window.innerWidth - pop.offsetWidth - 12, Math.max(12, r.left + window.scrollX));
  pop.style.top = top + 'px';
  pop.style.left = left + 'px';
}
function nextTour(){ tourIdx += 1; renderTourStep(); }
function endTour(){ tourIdx = -1; clearTourUI(); localStorage.setItem('watch_tour_done','1'); }
function startTour(force=false){
  if(!force && localStorage.getItem('watch_tour_done')==='1') return;
  tourIdx = 0; renderTourStep();
}

function renderTabs(){
  const rawIds=[...new Set(['mac-mini-openclaw','m1-worker','vps-edge-us',...allDevices.map(x=>x.deviceId)])];
  const byLabel = new Map();
  for(const id of rawIds){
    const lb = label(id);
    if(!byLabel.has(lb)) byLabel.set(lb, id);
  }
  const ids=[...byLabel.values()];
  if(!ids.includes(current) && ids.length) current = ids[0];
  document.getElementById('tabs').innerHTML = ids.map(id=>`<button class="tab ${id===current?'active':''}" onclick="switchDevice('${id}')">${label(id)}</button>`).join('') +
    `<button class='tab' onclick='startTour(true)'>新手引导</button>`+
    `<button class='btn-danger' onclick='restartGateway()'>重启网关</button>`;
}
function switchDevice(id){ current=id; renderTabs(); render(); }
function getCurrent(){ return allDevices.find(d=>d.deviceId===current) || allDevices[0]; }
function resourceRow(name,val,color){
  const p=pct(val);
  return `<div style='margin:8px 0'><div class='k'>${name} <span style='float:right'>${p.toFixed(1)}%</span></div><div class='bar'><div class='fill' style='width:${p}%;background:${color}'></div></div></div>`
}

async function restartGateway(){
  const d=getCurrent(); if(!d){alert('暂无设备'); return;}
  const ok = confirm(`确认重启 ${label(d.deviceId)} 的 OpenClaw 网关？`);
  if(!ok) return;
  try{
    const res = await fetch('/api/command/restart', {
      method:'POST',
      headers:{'Content-Type':'application/json','X-Watch-Token':API_TOKEN},
      body:JSON.stringify({deviceId:d.deviceId})
    });
    const j = await res.json();
    alert(j.ok ? `已下发重启命令（id=${j.commandId}）` : `下发失败: ${j.error||('HTTP '+res.status)}`);
  }catch(e){
    alert('下发失败: '+(e?.message||e));
  }
  run();
}

async function latestCommand(deviceId){
  const r = await fetch(`/api/commands/latest?deviceId=${encodeURIComponent(deviceId)}`);
  const j = await r.json();
  return j.command;
}

function localDateStr(){
  const t=new Date();
  const y=t.getFullYear(),m=String(t.getMonth()+1).padStart(2,'0'),d=String(t.getDate()).padStart(2,'0');
  return `${y}-${m}-${d}`;
}

async function renderTokenCard(deviceId){
  const tzOffsetMinutes = new Date().getTimezoneOffset();
  const date = localDateStr();
  const [sumRes, pricingRes] = await Promise.all([
    fetch(`/api/tokens/summary?deviceId=${encodeURIComponent(deviceId)}&date=${date}&tzOffsetMinutes=${tzOffsetMinutes}`),
    fetch('/api/pricing')
  ]);
  const sum = await sumRes.json();
  const pricing = await pricingRes.json();
  const pmap = {};
  (pricing.items||[]).forEach(x=>{ pmap[x.model]=x; });
  const common = ['moonshotai/kimi-k2','zai/glm-4.6','anthropic/claude-sonnet-4','google/gemini-3-pro-preview'];
  const models = [...new Set([...(sum.items||[]).map(i=>i.model), ...common])];

  const rows = models.map(model=>{
    const s = (sum.items||[]).find(i=>i.model===model) || {input_tokens:0,output_tokens:0,total_tokens:0,usd:0,input_per_1k:0,output_per_1k:0};
    const p = pmap[model] || {input_per_1k:s.input_per_1k||0, output_per_1k:s.output_per_1k||0};
    const mk = modelKey(model);
    return `<tr>
      <td><span class='model-chip'>${esc(model)}</span></td>
      <td>${Number(s.input_tokens||0).toLocaleString()}</td>
      <td>${Number(s.output_tokens||0).toLocaleString()}</td>
      <td>${Number(s.total_tokens||0).toLocaleString()}</td>
      <td><input class='price' id='pin_${mk}' value='${p.input_per_1k||0}'></td>
      <td><input class='price' id='pout_${mk}' value='${p.output_per_1k||0}'></td>
      <td>$${Number(s.usd||0).toFixed(4)}</td>
    </tr>`;
  }).join('');

  document.getElementById('tokenCard').innerHTML = `
    <div style='display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap'>
      ${titleWithHelp(`今日 Token / 成本（本地日期 ${date}）`,'token')}
      <button class='tab' onclick='savePricing()'>保存价格</button>
    </div>
    <div class='k' style='margin-top:6px'>按浏览器本地时区统计 · 设备：${esc(label(deviceId))}</div>
    <table class='token-table'>
      <thead><tr><th>模型</th><th>Input</th><th>Output</th><th>Total</th><th>Input $/1K</th><th>Output $/1K</th><th>估算$</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    <div class='summary-box'>
      <span class='k'>今日合计估算</span>
      <span class='v' style='font-size:20px;color:#0f172a'>$${Number(sum.total_usd||0).toFixed(4)}</span>
    </div>
  `;
}

async function savePricing(){
  const d=getCurrent();
  if(!d) return;
  const tzOffsetMinutes = new Date().getTimezoneOffset();
  const date = localDateStr();
  const sumRes = await fetch(`/api/tokens/summary?deviceId=${encodeURIComponent(d.deviceId)}&date=${date}&tzOffsetMinutes=${tzOffsetMinutes}`);
  const sum = await sumRes.json();
  const common = ['moonshotai/kimi-k2','zai/glm-4.6','anthropic/claude-sonnet-4','google/gemini-3-pro-preview'];
  const models = [...new Set([...(sum.items||[]).map(i=>i.model), ...common])];
  const items=[];
  for(const model of models){
    const mk=modelKey(model);
    const inp=parseFloat(document.getElementById('pin_'+mk)?.value||'0')||0;
    const outp=parseFloat(document.getElementById('pout_'+mk)?.value||'0')||0;
    items.push({model,input_per_1k:inp,output_per_1k:outp});
  }
  const r = await fetch('/api/pricing',{
    method:'POST',
    headers:{'Content-Type':'application/json','X-Watch-Token':API_TOKEN},
    body: JSON.stringify({items})
  });
  const j = await r.json();
  if(!j.ok){ alert('保存价格失败: '+(j.error||r.status)); return; }
  await renderTokenCard(d.deviceId);
  alert('价格已保存');
}

async function render(){
  const d=getCurrent(); if(!d){ document.getElementById('app').innerHTML=`<div class='card'>暂无设备上报</div>`; return; }
  const p=d.data||{}; const age=ageSec(d.timestamp); const online=age<=300;
  const oc=(p.openclaw||{});
  const sys=(p.system||{});
  const tg=(oc.telegram||{});
  const model = oc.model || 'unknown';
  const defaultModel = oc.defaultModel || 'unknown';
  const upd=oc.update||'unknown';
  const ver=oc.version||'unknown';
  const cpu=Number(sys.cpuPercent||0);
  const memTxt=sys.memUsed||'n/a';
  const diskTxt=sys.diskUsed||'n/a';
  const memNum=Number(sys.memPercent||0);
  const diskNum=Number(sys.diskPercent||0);
  const errs=(p.logs&&p.logs.errors)||[];
  const cron=(p.cron||{});
  const memh=(p.memory||{});
  const gw=(oc.gateway||{});
  const cmd = await latestCommand(d.deviceId);

  const now = new Date();
  const noisy = [/DEP0040/i,/punycode module is deprecated/i,/Suppressed AbortError/i,/This operation was aborted/i];
  const recent = errs.filter(e=>{ const m=e.match(/^(\\d{4}-\\d{2}-\\d{2}T[^\\s]+)/); if(!m) return false; const t=new Date(m[1]); return (now - t) <= 10*60*1000; }).filter(e=> !noisy.some(rx => rx.test(e)));
  const grouped={系统:[],浏览器:[],构建:[],其他:[]};
  for(const e of recent){
    const s=e.toLowerCase();
    if(s.includes('browser')||s.includes('tab not found')||s.includes('locator.click')) grouped['浏览器'].push(e);
    else if(s.includes('flutter')||s.includes('adb')||s.includes('build')) grouped['构建'].push(e);
    else if(s.includes('critical')||s.includes('gateway')||s.includes('openclaw')) grouped['系统'].push(e);
    else grouped['其他'].push(e);
  }

  const tgState = tg.enabled ? (tg.connected ? 'Connected' : 'Disconnected') : 'N/A';
  const tgCls = !tg.enabled ? 'warn' : (tg.connected ? 'ok' : 'err');
  const modelChanged = (model && defaultModel && model !== defaultModel);

  document.getElementById('app').innerHTML = `
    <div class='card' data-tour='status'>
      <div style='display:flex;justify-content:space-between;align-items:center'>${titleWithHelp('OpenClaw 状态','status')}<span class='badge ${online?'ok':'err'}'>${online?'运行中':'离线'}</span></div>
      <div class='quick'>
        <span class='badge ${tgCls}'>Telegram: ${tgState}</span>
        <span class='badge ${modelChanged?'err':'ok'}'>当前模型: ${esc(model)}${modelChanged?'（已偏离默认）':''}</span>
        <span class='badge warn'>默认模型: ${esc(defaultModel)}</span>
        <span class='badge warn'>Update: ${esc(upd)}</span>
      </div>
      <div class='row' style='margin-top:8px'>
        <div><div class='k'>版本</div><div class='v'>${esc(ver)}</div><div class='k' style='margin-top:4px'>最近上报: ${esc(d.timestamp)}（${age}s 前）</div></div>
        <div><div class='k'>Telegram Channel</div><div class='v'>${esc(tg.channel||'-')}</div><div class='k'>最后消息: ${esc(tg.lastSeen||'-')}</div></div>
      </div>
      ${cmd?`<div class='errbox' style='margin-top:10px;border-color:#fde68a;background:#fffbeb;color:#78350f'>最近命令 #${cmd.id}: ${cmd.action} · ${cmd.status}<br>${esc(cmd.updated_at||'')}</div>`:''}
    </div>
    <div class='card' data-tour='truth'>
      ${titleWithHelp('状态真值层','truth')}
      <div class='quick'>
        <span class='badge ${gw.reachable?'ok':'err'}'>Gateway: ${gw.reachable?'reachable':'unreachable'}</span>
        <span class='badge warn'>延迟: ${gw.latencyMs ?? '-'}ms</span>
        <span class='badge ${age<=300?'ok':'err'}'>collector age: ${age}s</span>
      </div>
      <div class='k' style='margin-top:6px'>数据更新时间：${esc(d.timestamp)}</div>
    </div>
    <div class='card' data-tour='cron'>
      ${titleWithHelp('Cron 任务总览（24h）','cron')}
      <div class='row'>
        <div><div class='k'>任务总数/启用</div><div class='v'>${Number(cron.jobsTotal||0)} / ${Number(cron.jobsEnabled||0)}</div></div>
        <div><div class='k'>运行结果（24h）</div><div class='v'>✅ ${Number(cron.runsOk24h||0)}  ·  ❌ ${Number(cron.runsFailed24h||0)}</div></div>
      </div>
    </div>
    <div class='card' data-tour='memory'>
      ${titleWithHelp('记忆健康','memory')}
      <div class='row'>
        <div><div class='k'>记忆同步失败次数（近期）</div><div class='v'>${Number(memh.syncFailedRecent||0)}</div></div>
        <div><div class='k'>记忆索引限流次数（429，近期）</div><div class='v'>${Number(memh.embedding429Recent||0)}</div></div>
      </div>
    </div>
    <div id='tokenCard' class='card' data-tour='token'><div class='k'>加载今日 Token 统计...</div></div>
    <div class='card'>
      ${titleWithHelp('系统资源','system')}
      ${resourceRow('CPU',cpu,'#10b981')}
      ${resourceRow('内存',memNum,'#3b82f6')}
      ${resourceRow('磁盘',diskNum,'#8b5cf6')}
      <div class='k'>内存原始: ${esc(memTxt)} · 磁盘原始: ${esc(diskTxt)}</div>
    </div>
    <div class='card'>
      ${titleWithHelp('设备信息','device')}
      <div class='row'>
        <div><div class='k'>设备</div><div class='v'>${esc(label(d.deviceId))}</div></div>
        <div><div class='k'>型号</div><div class='v'>${esc(sys.model||'-')}</div></div>
        <div><div class='k'>系统</div><div class='v'>${esc(sys.system||'-')}</div></div>
        <div><div class='k'>主机名</div><div class='v'>${esc(sys.hostname||d.deviceId)}</div></div>
      </div>
    </div>
    <div class='card'>
      <div style='color:#b91c1c'>${titleWithHelp(`错误日志（近10分钟 ${recent.length}）`,'errors')}</div>
      ${Object.entries(grouped).map(([k,v])=>`<div class='k' style='margin-top:8px'>${k}（${v.length}）</div>${(v.slice(0,8).map(e=>`<div class='errbox'>${esc(e)}</div>`).join(''))||''}`).join('') || '<div class="k">暂无错误</div>'}
    </div>`;

  await renderTokenCard(d.deviceId);
}

async function run(){
  const r=await fetch('/api/devices'); const j=await r.json();
  allDevices=j.devices||[];
  renderTabs(); await render();
  if(!tourBooted){
    startTour(false);
    tourBooted=true;
  }
}
run(); setInterval(run,15000);
</script></body></html>
    """


if __name__ == "__main__":
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    init_db()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8888")))

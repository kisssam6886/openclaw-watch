#!/usr/bin/env python3
import os
import re
import json
import shutil
import socket
import platform
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen
from urllib.parse import urlencode

API_URL = os.getenv("WATCH_API_URL", "http://127.0.0.1:8888/api/report")
TOKEN = os.getenv("WATCH_API_TOKEN", "change-me")
DEVICE_ID = os.getenv("WATCH_DEVICE_ID", socket.gethostname())
OPENCLAW_BIN = os.getenv("OPENCLAW_BIN", "")


def run(cmd, timeout=20):
    try:
        env = os.environ.copy()
        base = env.get("PATH", "")
        extra = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/root/.local/bin:/root/.local/share/pnpm"
        env["PATH"] = f"{extra}:{base}" if base else extra
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout, env=env)
        return ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
    except Exception as e:
        return str(e)


def get_openclaw_bin():
    if OPENCLAW_BIN:
        return OPENCLAW_BIN
    for p in ["/opt/homebrew/bin/openclaw", "/usr/local/bin/openclaw", "/usr/bin/openclaw", "/root/.local/bin/openclaw", "openclaw"]:
        out = run(f"{p} --version", timeout=8)
        if re.search(r"\d{4}\.\d+\.\d+", out):
            return p
    return "openclaw"


def detect_actual_model(oc_bin: str):
    patterns = [
        r"agent model:\s*([a-zA-Z0-9_./:-]+)",
        r"\bmodel=([a-zA-Z0-9_./:-]+)",
    ]

    all_txt = run(f"{oc_bin} status --all", timeout=90)
    for line in reversed(all_txt.splitlines()):
        for p in patterns:
            m = re.search(p, line, re.I)
            if m:
                v = (m.group(1) or "").strip()
                if v and v.lower() not in ("unknown", "default"):
                    return v

    lg = run(f"{oc_bin} logs --limit 400 2>/dev/null", timeout=20)
    for line in reversed(lg.splitlines()):
        for p in patterns:
            m = re.search(p, line, re.I)
            if m:
                v = (m.group(1) or "").strip()
                if v and v.lower() not in ("unknown", "default"):
                    return v
    return "unknown"


def parse_openclaw_status(text: str, status_json: dict, oc_bin: str):
    version = "unknown"
    cli_ver = run(f"{oc_bin} --version")
    mv = re.search(r"([0-9]{4}\.[0-9]+\.[0-9]+)", cli_ver)
    if mv:
        version = mv.group(1)

    update_line = "unknown"
    m2 = re.search(r"Update\s*[|│]\s*(.+)", text)
    if m2:
        update_line = m2.group(1).strip()
    elif isinstance(status_json, dict):
        latest = (((status_json.get("update") or {}).get("registry") or {}).get("latestVersion"))
        if latest:
            update_line = f"available · latest {latest}"

    has_warn = bool(re.search(r"\bwarn\b|\bcritical\b", text, re.I))

    default_model = "unknown"
    if isinstance(status_json, dict):
        default_model = (((status_json.get("sessions") or {}).get("defaults") or {}).get("model")) or "unknown"

    model = detect_actual_model(oc_bin)
    if model == "unknown":
        mm = re.search(r"\bmodel=([^|\s]+)", text)
        if mm:
            model = mm.group(1).strip()

    tg_enabled = False
    tg_connected = False
    tg_channel = "-"
    if isinstance(status_json, dict):
        chs = status_json.get("channelSummary") or []
        for ch in chs:
            if isinstance(ch, dict):
                if (ch.get("channel") or "").lower() == "telegram":
                    tg_enabled = True
                    tg_connected = bool(ch.get("connected"))
                    tg_channel = "telegram"
                    break
            elif isinstance(ch, str) and ch.lower() == "telegram":
                tg_enabled = True
                tg_connected = True
                tg_channel = "telegram"
                break
    if not tg_enabled:
        channel = ""
        cm = re.search(r"\bchannel=([^|\s]+)", text)
        if cm:
            channel = cm.group(1).strip()
        tg_enabled = (channel == "telegram") or ("telegram" in text.lower())
        tg_connected = tg_enabled
        tg_channel = channel or ("telegram" if tg_enabled else "-")

    sessions_recent = []
    try:
        sessions_recent = ((status_json or {}).get("sessions") or {}).get("recent") or []
    except Exception:
        sessions_recent = []

    slim_recent = []
    for s in sessions_recent:
        if not isinstance(s, dict):
            continue
        slim_recent.append({
            "key": s.get("key", ""),
            "sessionId": s.get("sessionId", ""),
            "updatedAt": s.get("updatedAt"),
            "model": s.get("model", "unknown"),
            "inputTokens": int(s.get("inputTokens") or 0),
            "outputTokens": int(s.get("outputTokens") or 0),
            "totalTokens": int(s.get("totalTokens") or 0),
        })

    gw = (status_json or {}).get("gateway") or {}
    gateway_info = {
        "reachable": bool(gw.get("reachable")),
        "latencyMs": gw.get("connectLatencyMs"),
        "url": gw.get("url", ""),
    }

    return {
        "version": version,
        "update": update_line,
        "hasWarn": has_warn,
        "model": model,
        "defaultModel": default_model,
        "gateway": gateway_info,
        "sessionsRecent": slim_recent,
        "telegram": {
            "enabled": tg_enabled,
            "connected": tg_connected,
            "channel": tg_channel,
            "lastSeen": datetime.now(timezone.utc).isoformat(),
        },
    }


def cpu_percent():
    sysname = platform.system().lower()
    if "darwin" in sysname:
        line = run("top -l 2 -n 0 | grep 'CPU usage' | tail -1")
        m = re.search(r"([0-9.]+)%\s*idle", line)
        if m:
            return round(100 - float(m.group(1)), 1)
    else:
        line = run("top -bn1 | grep 'Cpu(s)' | head -1")
        m = re.search(r"([0-9.]+)\s*id", line)
        if m:
            return round(100 - float(m.group(1)), 1)
    return -1.0


def mem_info():
    sysname = platform.system().lower()
    if "darwin" in sysname:
        vm = run("vm_stat")
        mem_total_line = run("/usr/sbin/sysctl -n hw.memsize")
        try:
            pz = re.search(r"page size of\s+(\d+)\s+bytes", vm)
            page_size = int(pz.group(1)) if pz else 4096
            mem_total = int(mem_total_line.strip())
            vals = {}
            for line in vm.splitlines():
                mm = re.match(r"([^:]+):\s*([0-9.]+)", line)
                if mm:
                    vals[mm.group(1).strip()] = int(float(mm.group(2)))
            free_pages = vals.get("Pages free", 0) + vals.get("Pages speculative", 0)
            used_bytes = max(0, mem_total - free_pages * page_size)
            pct = (used_bytes / mem_total) * 100 if mem_total else 0
            return {"memPercent": round(pct, 1), "memUsed": f"{used_bytes/1024/1024/1024:.1f} / {mem_total/1024/1024/1024:.1f} GB ({pct:.1f}%)"}
        except Exception:
            return {"memPercent": -1, "memUsed": "unknown"}
    else:
        mem = run("cat /proc/meminfo")
        try:
            total = int(re.search(r"MemTotal:\s*(\d+)", mem).group(1))
            avail = int(re.search(r"MemAvailable:\s*(\d+)", mem).group(1))
            used = total - avail
            pct = used / total * 100 if total else 0
            return {"memPercent": round(pct, 1), "memUsed": f"{used/1024/1024:.1f} / {total/1024/1024:.1f} GB ({pct:.1f}%)"}
        except Exception:
            return {"memPercent": -1, "memUsed": "unknown"}


def disk_info():
    du = shutil.disk_usage("/")
    pct = (du.used / du.total) * 100 if du.total else 0
    return {"diskPercent": round(pct, 1), "diskUsed": f"{du.used/1024/1024/1024:.1f} / {du.total/1024/1024/1024:.1f} GB ({pct:.1f}%)"}


def device_info():
    sysname = platform.system()
    kernel = platform.release()
    model = run("/usr/sbin/sysctl -n machdep.cpu.brand_string" if sysname == "Darwin" else "cat /proc/cpuinfo | grep 'model name' | head -1 | cut -d: -f2")
    return {"hostname": socket.gethostname(), "system": f"{sysname} {kernel}", "model": model.strip()[:120]}


def get_system():
    mem = mem_info()
    disk = disk_info()
    return {
        "cpuPercent": cpu_percent(),
        "memPercent": mem.get("memPercent", -1),
        "memUsed": mem.get("memUsed", "unknown"),
        "diskPercent": disk.get("diskPercent", -1),
        "diskUsed": disk.get("diskUsed", "unknown"),
        **device_info(),
    }


def get_errors(oc_bin: str):
    lg = run(f"{oc_bin} logs --limit 200 2>/dev/null")
    lines = [x.strip() for x in lg.splitlines() if re.search(r"error|failed|critical|exception", x, re.I)]
    return lines[-30:]


def get_memory_health(oc_bin: str):
    lg = run(f"{oc_bin} logs --limit 400 2>/dev/null")
    lines = [x.strip() for x in lg.splitlines()]
    sync_failed = sum(1 for x in lines if "memory sync failed" in x.lower())
    emb_429 = sum(1 for x in lines if "gemini embeddings failed: 429" in x.lower())
    return {
        "syncFailedRecent": sync_failed,
        "embedding429Recent": emb_429,
    }


def get_cron_summary():
    base = Path.home() / ".openclaw" / "cron"
    jobs_file = base / "jobs.json"
    runs_dir = base / "runs"
    enabled = 0
    total = 0
    try:
        if jobs_file.exists():
            j = json.loads(jobs_file.read_text())
            jobs = j.get("jobs") or []
            total = len(jobs)
            enabled = sum(1 for x in jobs if isinstance(x, dict) and x.get("enabled", True))
    except Exception:
        pass

    ok24 = 0
    fail24 = 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    try:
        if runs_dir.exists():
            for f in runs_dir.glob("*.jsonl"):
                try:
                    lines = f.read_text().splitlines()[-20:]
                except Exception:
                    continue
                for ln in lines:
                    try:
                        o = json.loads(ln)
                    except Exception:
                        continue
                    ts = o.get("ts")
                    if not ts:
                        continue
                    t = datetime.fromtimestamp(int(ts)/1000, tz=timezone.utc)
                    if t < cutoff:
                        continue
                    st = str(o.get("status", "")).lower()
                    if st == "ok":
                        ok24 += 1
                    elif st:
                        fail24 += 1
    except Exception:
        pass

    return {
        "jobsTotal": total,
        "jobsEnabled": enabled,
        "runsOk24h": ok24,
        "runsFailed24h": fail24,
    }


def api_get_json(url: str, timeout=10):
    req = Request(url, method="GET", headers={"X-Watch-Token": TOKEN})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def api_post_json(url: str, body: dict, timeout=15):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(url, data=data, method="POST", headers={"Content-Type": "application/json", "X-Watch-Token": TOKEN})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def handle_commands(oc_bin: str):
    try:
        base = API_URL.split("/api/report")[0]
        q = urlencode({"deviceId": DEVICE_ID, "token": TOKEN})
        j = api_get_json(f"{base}/api/commands/next?{q}")
        cmd = j.get("command")
        if not cmd:
            return
        cmd_id = cmd.get("id")
        action = cmd.get("action")
        if action == "restart_gateway":
            out = run(f"{oc_bin} gateway restart", timeout=90)
            failed = bool(re.search(r"error|failed", out, re.I))
            api_post_json(f"{base}/api/commands/{cmd_id}/result", {
                "status": "failed" if failed else "done",
                "result": out[-4000:],
            })
        else:
            api_post_json(f"{base}/api/commands/{cmd_id}/result", {"status": "failed", "result": f"unknown action: {action}"})
    except Exception:
        pass


def main():
    oc_bin = get_openclaw_bin()
    status = run(f"{oc_bin} status", timeout=45)
    status_json_raw = run(f"{oc_bin} status --json", timeout=45)
    try:
        status_json = json.loads(status_json_raw)
    except Exception:
        status_json = {}
    oc = parse_openclaw_status(status, status_json, oc_bin)

    payload = {
        "deviceId": DEVICE_ID,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "openclaw": {**oc, "statusRaw": status[:4000]},
        "system": get_system(),
        "cron": get_cron_summary(),
        "memory": get_memory_health(oc_bin),
        "logs": {"errors": get_errors(oc_bin)},
    }
    api_post_json(API_URL, payload)
    handle_commands(oc_bin)
    print('{"ok":true}')


if __name__ == "__main__":
    main()

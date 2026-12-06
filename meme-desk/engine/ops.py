"""OPS tooling: the Engine loop, tick mode, supervisor (up/down), doctor, backups.

Grok Bot facts this handles (GROKBOT_FACTS.md): the venv does not survive a computer update/Recover/Reset (bin/desk
re-runs bootstrap.sh when it is missing); background-process survival is undocumented (doctor measures supervisor
uptime; if it keeps dying, OPS switches to tick mode: a routine runs `desk tick`, Lane B stays SHADOW).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import traceback

from . import db, limits
from .config import cfg
from .util import central, code_root, home, iso, now, parse_ts, runtime_dir

LOOP_SECONDS = 15


def _due(name: str, seconds: float) -> bool:
    last = db.get_state(f"due:{name}")
    if last and (now() - parse_ts(last)).total_seconds() < seconds:
        return False
    db.set_state(f"due:{name}", iso(now()))
    return True


def _daily_at(name: str, hhmm: str) -> bool:
    """True once per Central day, at or after HH:MM Central."""
    c = central(now())
    h, m = (int(x) for x in hhmm.split(":"))
    key = f"daily:{name}:{c.strftime('%Y-%m-%d')}"
    if (c.hour, c.minute) >= (h, m) and not db.get_state(key):
        db.set_state(key, iso(now()))
        return True
    return False


def iteration() -> dict:
    """One pass of everything the Engine does. The daemon runs it every 15 s; tick mode runs it once."""
    from . import alerts, court, execution, exits, killswitch, laneb, pipeline, reports, webhooks
    out = {}
    db.set_state("hb:engine", iso(now()))
    if not db.get_state("strategy_book"):
        from . import evidence
        evidence.seed_book_if_empty()  # a fresh or restored DB never runs without the committed evidence
    ks_age = killswitch.heartbeat_age("killswitch")
    if ks_age is None or ks_age > cfg()["killswitch"]["heartbeat_max_seconds"]:
        if not db.get_state("ks_dead_alerted"):
            alerts.alert("kill", "Kill-switch heartbeat lost: Engine stops opening risk until it is back.")
            db.set_state("ks_dead_alerted", iso(now()))
    else:
        db.del_state("ks_dead_alerted")
    steps = [("telegram", lambda: alerts.poll()),
             ("entries", lambda: [execution.poll_entry(o["id"]) for o in execution.open_orders()
                                  if o["purpose"] == "ENTRY"]),
             ("manage", exits.manage_all),
             ("court", court.process_deadlines),
             ("webhook_retry", webhooks.retry_offline)]
    if _due("laneA", 300):
        steps.append(("laneA", pipeline.scan))
    if _due("laneB", 60):
        steps.append(("laneB", laneb.tick))
    for name, fn in steps:
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
            traceback.print_exc(file=sys.stderr)
    sched = cfg()["schedule_central"]
    if _daily_at("telegram_line", sched["telegram_line"]):
        alerts.alert("daily_line", reports.telegram_line())
    if _daily_at("book_review", "14:00"):
        exits.book_review_due()
    if _daily_at("practice", "10:00"):
        out["practice"] = pipeline.practice_case_if_due()
    if _daily_at("backup", "02:30"):
        out["backup"] = backup()
    if _daily_at("laneb_book", "06:20"):
        out["laneb_book"] = laneb.update_book()
    return out


def loop_main() -> None:
    from . import settle
    db.set_state("run_mode", "daemon")
    try:
        settle.after_downtime()
    except Exception:
        traceback.print_exc(file=sys.stderr)
    while True:
        t0 = time.time()
        try:
            iteration()
        except Exception:
            traceback.print_exc(file=sys.stderr)
        time.sleep(max(1.0, LOOP_SECONDS - (time.time() - t0)))


def tick() -> dict:
    """Tick mode: one kill-switch check + one Engine pass. Used when background processes don't survive."""
    from . import killswitch, settle
    if not supervisor_alive():
        db.set_state("run_mode", "tick")
    out = {"settle": None}
    try:
        out["settle"] = settle.after_downtime()
    except Exception as e:
        out["settle"] = {"error": type(e).__name__}
    out["killswitch"] = {k: v for k, v in killswitch.check().items() if k in ("actions", "dd", "daily", "weekly")}
    out["engine"] = iteration()
    out["killswitch_after"] = {k: v for k, v in killswitch.check().items() if k in ("actions",)}
    return out


# ------------------------------------------------------------------ supervisor

def _pidfile():
    return runtime_dir("runtime") / "supervisor.pid"


def supervisor_alive() -> bool:
    p = _pidfile()
    if not p.exists():
        return False
    try:
        pid = int(json.loads(p.read_text())["pid"])
        os.kill(pid, 0)
        return True
    except (OSError, ValueError, KeyError):
        return False


def supervisor_main() -> None:
    """Restart crashed children with backoff. Children: the Engine loop and the kill switch."""
    _pidfile().write_text(json.dumps({"pid": os.getpid(), "started": iso(now())}))
    logs = runtime_dir("logs")
    procs: dict[str, subprocess.Popen] = {}
    fails: dict[str, int] = {}
    cmds = {"engine": [sys.executable, "-m", "engine.loop"], "killswitch": [sys.executable, "-m", "engine.killswitch"]}
    stop = {"flag": False}

    def _term(*_):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    while not stop["flag"]:
        for name, cmd in cmds.items():
            p = procs.get(name)
            if p is None or p.poll() is not None:
                if p is not None:
                    fails[name] = fails.get(name, 0) + 1
                    time.sleep(min(60, 2 ** min(fails[name], 6)))
                log = open(logs / f"{name}.log", "a")
                procs[name] = subprocess.Popen(cmd, cwd=str(code_root()), stdout=log, stderr=log,
                                               env={**os.environ})
        time.sleep(5)
    db.set_state("run_mode", "down")
    for p in procs.values():
        p.terminate()
    _pidfile().unlink(missing_ok=True)


def up() -> dict:
    if supervisor_alive():
        return {"ok": True, "note": "already running"}
    db.set_state("run_mode", "daemon")
    log = open(runtime_dir("logs") / "supervisor.log", "a")
    subprocess.Popen([sys.executable, "-m", "engine.supervisor"], cwd=str(code_root()), stdout=log, stderr=log,
                     start_new_session=True, env={**os.environ})
    time.sleep(2)
    return {"ok": supervisor_alive(), "note": "supervisor started (engine + kill switch)"}


def down() -> dict:
    db.set_state("run_mode", "down")
    p = _pidfile()
    if not p.exists():
        return {"ok": True, "note": "not running"}
    try:
        os.kill(int(json.loads(p.read_text())["pid"]), signal.SIGTERM)
    except OSError:
        pass
    return {"ok": True, "note": "stop requested. Lane A stops rest at the venue; Lane B settles on restart."}


# ------------------------------------------------------------------ backups and doctor

def backup() -> dict:
    d = runtime_dir("backups")
    dst = d / f"desk-{now().strftime('%Y%m%d')}.db"
    src = sqlite3.connect(str(db.db_path()))
    out = sqlite3.connect(str(dst))
    src.backup(out)
    out.close()
    src.close()
    keep = int(cfg()["killswitch"]["backups_keep"])
    files = sorted(d.glob("desk-*.db"))
    for old in files[:-keep]:
        old.unlink()
    return {"ok": True, "file": str(dst), "kept": min(len(files), keep)}


def _probe(name, fn):
    t0 = time.time()
    try:
        r = fn()
        return {"name": name, "ok": bool(r), "ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return {"name": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}


def doctor(fix: bool = False) -> dict:
    from . import feeds, integrity, keys, killswitch
    out: dict = {"ts": iso(now()), "checks": []}
    add = out["checks"].append
    add({"name": "python", "ok": sys.version_info >= (3, 10), "version": sys.version.split()[0]})
    for mod in ("yaml", "jsonschema"):
        try:
            __import__(mod)
            add({"name": f"import {mod}", "ok": True})
        except ImportError:
            add({"name": f"import {mod}", "ok": False, "fix": "bash bootstrap.sh"})
    try:
        __import__("anthropic")
        add({"name": "import anthropic (COUNSEL)", "ok": True})
    except ImportError:
        add({"name": "import anthropic (COUNSEL)", "ok": not keys.get("ANTHROPIC_API_KEY"),
             "note": "needed only if COUNSEL is on"})
    db.connect()
    limits.seed_if_first_start()
    add({"name": "database", "ok": True, "path": str(db.db_path())})
    try:
        pres = keys.present()
        add({"name": "env file permissions", "ok": True})
    except keys.KeyFileError as e:
        pres = {}
        add({"name": "env file permissions", "ok": False, "error": str(e)})
    add({"name": "keys present (names only)", "ok": True, "present": sorted(k for k, v in pres.items() if v),
         "missing": sorted(k for k, v in pres.items() if not v)})
    add({"name": "secret-card dummy (MEMEDESK_DUMMY in environment)", "ok": bool(os.environ.get("MEMEDESK_DUMMY")),
         "note": "if false, programs cannot read secure-secret-card values: use .env (chmod 600)"})
    alive = supervisor_alive()
    started = None
    if _pidfile().exists():
        started = json.loads(_pidfile().read_text()).get("started")
    add({"name": "supervisor (background processes)", "ok": alive or db.get_state("run_mode") == "tick",
         "alive": alive, "started": started, "run_mode": db.get_state("run_mode")})
    for hb in ("engine", "killswitch"):
        add({"name": f"heartbeat {hb}", "ok": (killswitch.heartbeat_age(hb) or 1e9) < 300,
             "age_s": killswitch.heartbeat_age(hb)})
    integ = integrity.check()
    add({"name": "integrity", "ok": integ["ok"], **{k: integ[k] for k in ("recorded", "changed")}})
    du = shutil.disk_usage(str(home()))
    add({"name": "disk free", "ok": du.free > 500_000_000, "free_mb": du.free // 1_000_000})
    add(_probe("feed alpaca quotes", lambda: feeds.alpaca_quotes(["DOGE/USD"])))
    add(_probe("feed rugcheck", lambda: feeds.rugcheck_new_tokens() is not None))
    add(_probe("feed dexscreener", lambda: feeds.dexscreener_pair("DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263")))
    add(_probe("feed jupiter", lambda: feeds.jupiter_quote(feeds.SOL_MINT,
                                                          "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", 10_000_000)))
    add(_probe("feed solana rpc", lambda: feeds.solana_rpc("getHealth", []) == "ok"))
    try:
        q = feeds.alpaca_quotes(["BTC/USD"]).get("BTC/USD")
    except Exception:
        q = None
    if q and q.get("t"):
        skew = (now() - parse_ts(q["t"][:19] + "Z")).total_seconds()
        add({"name": "clock vs venue quote time", "ok": -5 < skew < 120, "seconds": round(skew, 1)})
    if keys.get("ALPACA_PAPER_KEY_ID"):
        from .broker import AlpacaPaper
        try:
            acct = AlpacaPaper().account()
            cs = acct.get("crypto_status")
            mode = "alpaca" if cs == "ACTIVE" else "virtual"
            db.set_state("laneA_broker", mode)
            assets = AlpacaPaper().crypto_assets()
            listed = sorted(a["symbol"] for a in assets if a.get("tradable"))
            add({"name": "alpaca paper account", "ok": True, "crypto_status": cs, "laneA_mode": mode,
                 "laneA_universe_listed": [s for s in listed if s.split("/")[0] in
                                           ("DOGE", "SHIB", "PEPE", "TRUMP", "BONK", "WIF", "FLOKI", "POPCAT")]})
        except Exception as e:
            db.set_state("laneA_broker", "virtual")
            add({"name": "alpaca paper account", "ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}",
                 "laneA_mode": "virtual"})
    else:
        db.set_state("laneA_broker", "virtual")
        add({"name": "alpaca paper account", "ok": False, "note": "no keys: Lane A runs virtual paper at live quotes"})
    if fix:
        fixes = []
        if not alive and db.get_state("run_mode") != "tick":
            fixes.append(up())
        logs = runtime_dir("logs")
        for f in logs.glob("*.log"):
            if f.stat().st_size > 50_000_000:
                f.rename(f.with_suffix(".log.1"))
                fixes.append(f"rotated {f.name}")
        out["fixes"] = fixes
    out["ok"] = all(c.get("ok") for c in out["checks"] if not c["name"].startswith(("secret-card", "alpaca")))
    return out


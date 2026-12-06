import shutil
import tempfile
from pathlib import Path

from engine import alerts, config, db, limits
from engine.util import code_root


def test_limits_seeded_once_and_file_edits_change_nothing(fresh, monkeypatch):
    assert limits.get("A.risk_per_trade") == 0.005
    copy = Path(tempfile.mkdtemp()) / "md"
    shutil.copytree(code_root(), copy, ignore=shutil.ignore_patterns(".venv", ".git", "runtime", "dist"))
    cfgp = copy / "config" / "desk.yaml"
    cfgp.write_text(cfgp.read_text().replace("risk_per_trade: 0.005", "risk_per_trade: 0.5"))
    monkeypatch.setenv("DESK_CODE_ROOT", str(copy))
    config._load.cache_clear()
    assert config.cfg()["lanes"]["A"]["risk_per_trade"] == 0.5  # the file says 50%...
    assert limits.get("A.risk_per_trade") == 0.005              # ...the desk still uses the database value
    assert limits.seed_if_first_start() is False
    config._load.cache_clear()


def test_owner_lowering_applies_at_once_raising_needs_code(fresh, monkeypatch):
    sent = []
    monkeypatch.setattr(alerts, "send", lambda t: sent.append(t) or True)
    alerts.handle("LIMIT A.risk_per_trade 0.003")
    assert limits.get("A.risk_per_trade") == 0.003
    alerts.handle("LIMIT A.risk_per_trade 0.01")
    assert limits.get("A.risk_per_trade") == 0.003
    code = sent[-1].split("CONFIRM ")[1].strip()
    alerts.handle("CONFIRM 000000" if code != "000000" else "CONFIRM 111111")
    assert limits.get("A.risk_per_trade") == 0.003
    alerts.handle(f"CONFIRM {code}")
    assert limits.get("A.risk_per_trade") == 0.01
    alerts.handle(f"CONFIRM {code}")  # one-time: reuse does nothing
    assert db.one("SELECT COUNT(*) n FROM otp_uses")["n"] == 1


def test_telegram_ignores_other_chats(fresh, monkeypatch):
    from engine import net
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    body = b'{"ok":true,"result":[{"update_id":5,"message":{"chat":{"id":999},"text":"STOP"}}]}'
    monkeypatch.setattr(net, "allowed_hosts", lambda: {"api.telegram.org"})
    monkeypatch.setattr(net, "TRANSPORT", lambda *a: net.Response(200, body))
    assert alerts.poll() == []
    r = db.one("SELECT from_owner, text FROM telegram_log WHERE direction='in'")
    assert r["from_owner"] == 0 and r["text"] == "STOP"
    from engine import halts
    assert not halts.desk_off()

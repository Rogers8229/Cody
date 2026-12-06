import os

import pytest

from engine import audit, db, keys, webhooks


def test_scan_finds_planted_key_outside_env(fresh):
    (fresh / ".env").write_text("TELEGRAM_BOT_TOKEN=1234567890:" + "A" * 35 + "\n")
    os.chmod(fresh / ".env", 0o600)
    (fresh / "notes.txt").write_text("oops 1234567890:" + "A" * 35 + " pasted here")
    res = audit.secrets_scan(str(fresh))
    assert not res["ok"]
    assert all(".env" not in f["file"] for f in res["findings"])
    assert any("notes.txt" in f["file"] for f in res["findings"])
    assert "AAAA" * 5 not in str(res)  # findings are masked
    assert db.one("SELECT kind FROM incidents ORDER BY id DESC LIMIT 1")["kind"] == "secret_leak"


def test_env_permissions_enforced(fresh):
    (fresh / ".env").write_text("HELIUS_API_KEY=abcdefgh12345678\n")
    os.chmod(fresh / ".env", 0o644)
    with pytest.raises(keys.KeyFileError):
        keys.get("HELIUS_API_KEY")
    os.chmod(fresh / ".env", 0o600)
    assert keys.get("HELIUS_API_KEY") == "abcdefgh12345678"


def test_redaction_and_cli_output_never_prints_keys(fresh, capsys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secretvalue-1234567890")
    assert "sk-ant" not in keys.redact("key is sk-ant-secretvalue-1234567890")
    from engine import cli
    cli.main(["--as", "OPS", "usage"])
    assert "secretvalue" not in capsys.readouterr().out


def test_webhook_body_never_carries_a_key(fresh, monkeypatch):
    from engine import net
    seen = {}
    monkeypatch.setenv("WEBHOOK_RISK_URL", "https://hooks.example.test/risk")
    monkeypatch.setenv("WEBHOOK_RISK_KEY", "whkey-should-not-leak-123")

    def tr(method, url, headers, body, timeout):
        seen["body"], seen["auth"] = body.decode(), headers.get("Authorization")
        return net.Response(200, b"{}")
    monkeypatch.setattr(net, "TRANSPORT", tr)
    webhooks.dispatch("limit-event", "X1", "A", None, "daily loss reached")
    assert "whkey" not in seen["body"] and seen["auth"] == "Bearer whkey-should-not-leak-123"
    assert set(__import__("json").loads(seen["body"])) == {"event", "id", "lane", "deadline", "summary"}

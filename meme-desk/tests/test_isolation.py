"""Static scans that fail the build: account-wide calls, withdraw/transfer, private-key/seed handling, hardcoded keys,
requests to hosts missing from data/SOURCES.md."""
import re
from pathlib import Path

import pytest

from engine import net
from engine.util import code_root

CODE = sorted((code_root() / "engine").glob("*.py"))
SRC = {p.name: p.read_text() for p in CODE}


def _hosts(block):
    text = (code_root() / "data" / "SOURCES.md").read_text()
    m = re.search(rf"```{block}\n(.*?)```", text, re.S)
    return {h.strip() for h in m.group(1).splitlines() if h.strip()}


def test_no_account_wide_calls():
    for name, s in SRC.items():
        for line in s.splitlines():
            if '"DELETE"' in line:
                assert "/v2/orders/{" in line, f"{name}: DELETE must target one order id: {line.strip()}"
        assert not re.search(r"cancel_all|close_all_positions|liquidate", s, re.I) or name in ("execution.py",
                                                                                           "killswitch.py"), name
    ex = SRC["execution.py"]
    assert "def cancel_all_desk_orders" in ex and "open_orders()" in ex  # only orders this desk recorded


def test_no_withdraw_or_transfer_endpoints():
    for name, s in SRC.items():
        assert not re.search(r"/v2/(transfers|wallets|ach_relationships)|withdraw\w*\s*\(", s), name


def test_no_private_key_or_seed_handling():
    pat = re.compile(r"\b(Keypair|mnemonic|bip39|solders|nacl|sign_transaction|signTransaction|sendTransaction|"
                     r"send_transaction|private_key\s*=|secret_key\s*=|from_seed)\b")
    for name, s in SRC.items():
        assert not pat.search(s), f"{name}: {pat.search(s)}"


def test_no_hardcoded_keys():
    pats = [r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b", r"sk-ant-[A-Za-z0-9_-]{20,}", r"\bxai-[A-Za-z0-9]{20,}",
            r"\bPK[A-Z0-9]{16,24}\b", r"api-key=[0-9a-fA-F-]{30,}"]
    for name, s in SRC.items():
        for p in pats:
            assert not re.search(p, s), f"{name} matches {p}"


def test_every_literal_url_host_is_in_sources():
    allowed = _hosts("allowed-hosts") | _hosts("link-only-hosts")
    for name, s in SRC.items():
        if name == "sim.py":
            continue
        for host in re.findall(r"https://([a-z0-9.-]+)", s):
            assert host in allowed, f"{name}: {host} not in data/SOURCES.md"


def test_runtime_refuses_unlisted_host():
    with pytest.raises(net.HostNotAllowed):
        net.check_url("https://evil.example.com/x")
    with pytest.raises(net.HostNotAllowed):
        net.check_url("http://api.rugcheck.xyz/v1/x")
    net.check_url("https://api.rugcheck.xyz/v1/stats/new_tokens")


def test_orders_must_be_meme_tagged():
    from engine import broker
    f = broker.Fake()
    with pytest.raises(broker.BrokerError):
        f.place_limit_buy("NOTOURS-1", "DOGE/USD", 1, 1.0)
    with pytest.raises(broker.BrokerError):
        f.place_limit_buy("MEME-1", "DOGE/USD", 1, 1.0) and f.place_limit_buy("MEME-1", "DOGE/USD", 1, 1.0)


def test_paper_only_no_live_endpoint():
    assert "api.alpaca.markets" not in _hosts("allowed-hosts")
    assert "https://api.alpaca.markets" not in "".join(SRC.values())

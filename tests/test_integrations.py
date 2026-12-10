"""The shared rule, and each third-party bridge.

Bridge tests skip themselves when their optional library is not installed:
    pip install -e '.[lab]'        # backtesting.py + vectorbt
    pip install -e '.[freqtrade]'  # freqtrade
"""
import importlib.util
import random
from pathlib import Path

import pytest

from cody.config import Config
from cody.risk import ContractGate
from cody.signals import contract_ok, gambler_entry, gambler_score
from cody.strategies.gambler import GamblerStrategy

ROOT = Path(__file__).resolve().parents[1]


def _cfg(days: int = 3) -> Config:
    cfg = Config.load(ROOT / "config" / "default.yaml")
    cfg.backtest.days = days
    return cfg


def _random_snaps(snap_factory, n=400, seed=1):
    rng = random.Random(seed)
    for _ in range(n):
        yield snap_factory(
            buy_pressure=rng.uniform(0.3, 0.9),
            volume_5m_usd=rng.uniform(0, 20_000),
            volume_24h_usd=rng.uniform(100_000, 2_000_000),
            price=1.0, price_5m_ago=rng.uniform(0.85, 1.05),
            age_s=rng.uniform(-60, 4000),
            top10_holder_pct=rng.uniform(0.05, 0.4),
            liquidity_usd=rng.uniform(5_000, 200_000),
            mint_authority_revoked=rng.random() < 0.8,
            lp_locked=rng.random() < 0.8,
            honeypot=rng.random() < 0.1,
        )


# --- the shared rule -------------------------------------------------------
def test_shared_contract_rule_matches_contract_gate(snap_factory,
                                                    order_factory,
                                                    portfolio_factory):
    """signals.contract_ok and risk.ContractGate must never disagree."""
    cfg = _cfg()
    gate, order, pf = ContractGate(), order_factory(), portfolio_factory()
    for s in _random_snaps(snap_factory):
        expected = bool(gate.check(order, s, pf, {}, 0.0, cfg.risk))
        got = contract_ok(s.mint_authority_revoked, s.lp_locked, s.honeypot,
                          s.top10_holder_pct, s.liquidity_usd, s.age_s,
                          cfg.risk)
        assert got is expected


def test_shared_entry_rule_vectorises_identically(snap_factory):
    """The scalar and pandas forms of the rule give the same answer."""
    pd = pytest.importorskip("pandas")
    cfg = _cfg()
    snaps = list(_random_snaps(snap_factory, seed=2))
    df = pd.DataFrame({
        "bp": [s.buy_pressure for s in snaps],
        "surge": [s.volume_surge for s in snaps],
        "chg": [s.change_5m for s in snaps],
        "age": [s.age_s for s in snaps],
    })
    vec = gambler_entry(df.bp, df.surge, df.chg, df.age, cfg.gambler)
    scalar = [gambler_entry(s.buy_pressure, s.volume_surge, s.change_5m,
                            s.age_s, cfg.gambler) for s in snaps]
    assert list(vec) == scalar
    assert any(scalar) and not all(scalar)
    vscore = gambler_score(df.bp, df.surge, df.chg)
    assert list(vscore) == pytest.approx(
        [GamblerStrategy(cfg.gambler, cfg.risk)._score(s) for s in snaps])


# --- market frames ---------------------------------------------------------
def test_market_frames_match_simulator_snapshots():
    pytest.importorskip("pandas")
    from cody.integrations.market_frames import generate_market, token_frames

    cfg = _cfg()
    md = generate_market(cfg)
    frames = token_frames(cfg, md)
    assert frames
    tokens = {t.mint: t for t in md.tokens}
    for mint, df in list(frames.items())[:20]:
        assert (df["High"] >= df["Low"]).all()
        assert ((df["Close"] <= df["High"]) & (df["Close"] >= df["Low"])).all()
        ts = df.index[5].timestamp()
        snap = tokens[mint].snapshot(ts)
        assert df["Close"].iloc[5] == pytest.approx(snap.price)
        assert df["buy_pressure"].iloc[5] == pytest.approx(snap.buy_pressure)
        # bars sit on the simulator's own clock
        assert (ts - md.start_ts) % cfg.backtest.step_s == 0


# --- backtesting.py --------------------------------------------------------
def test_backtesting_py_crosscheck_agrees_with_cody():
    pytest.importorskip("backtesting")
    from cody.integrations.backtesting_py import run_crosscheck

    r = run_crosscheck(_cfg(days=10), trade_on_close=True)
    assert r.trades > 0
    # same rule, same market: the trade counts should be close
    assert abs(r.trades - r.native_trades) <= max(3, 0.15 * r.native_trades)
    # the contract gate means rugs and honeypots never get traded
    for kind in ("rug", "honeypot"):
        assert r.by_kind.get(kind, {}).get("trades", 0) == 0


# --- vectorbt --------------------------------------------------------------
def test_vbt_sweep_and_out_of_sample():
    pytest.importorskip("vectorbt")
    from cody.integrations.vbt_sweep import run_sweep, validate_out_of_sample

    cfg = _cfg(days=5)
    grid = {"min_score": [0.55, 0.65], "trailing_stop_pct": [0.1, 0.2]}
    res = run_sweep(cfg, grid, train_seed=7)
    assert res.combos == 4
    assert all(r.trades >= 0 for r in res.rows)
    validate_out_of_sample(cfg, res, [101], top=1, min_trades=1)
    labels = [v.label for v in res.validations]
    assert labels[0] == "defaults" and len(labels) == 2
    assert isinstance(res.verdict, str)


def test_vbt_sweep_refuses_train_seed_in_test_set():
    pytest.importorskip("vectorbt")
    from cody.config import ConfigError
    from cody.integrations.vbt_sweep import SweepResult, validate_out_of_sample

    res = SweepResult(train_seed=7, test_seeds=[], combos=0, rows=[])
    with pytest.raises(ConfigError):
        validate_out_of_sample(_cfg(), res, [7, 8])


def test_sweep_grid_rejects_unknown_keys(tmp_path):
    pytest.importorskip("yaml")
    from cody.config import ConfigError
    from cody.integrations.vbt_sweep import load_grid

    p = tmp_path / "g.yaml"
    p.write_text("grid:\n  risk_per_trade_pct: [0.5]\n")
    with pytest.raises(ConfigError):
        load_grid(p)
    assert load_grid(ROOT / "config" / "sweep.yaml")


# --- freqtrade -------------------------------------------------------------
def _load_ft_strategy():
    pytest.importorskip("freqtrade")
    path = ROOT / "freqtrade_user_data" / "strategies" / "CodyGambler.py"
    spec = importlib.util.spec_from_file_location("CodyGambler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _candles(n=600, seed=3):
    pd = pytest.importorskip("pandas")
    rng = random.Random(seed)
    price, rows = 1.0, []
    for i in range(n):
        o = price
        drift = 0.05 if 400 <= i < 410 else 0.0  # a pump the rule should see
        price *= 1 + rng.gauss(drift, 0.003)
        vol = rng.uniform(1_000, 2_000) * (6 if 400 <= i < 410 else 1)
        rows.append({"date": pd.Timestamp("2026-01-01", tz="UTC")
                     + pd.Timedelta(minutes=5 * i), "open": o,
                     "high": max(o, price) * 1.001,
                     "low": min(o, price) * 0.999,
                     "close": price, "volume": vol})
    return pd.DataFrame(rows)


def test_freqtrade_strategy_defaults_to_exchange_settings():
    """Without CODY_CONFIG the strategy must load config/exchange.yaml: the
    on-chain defaults want +3% in one 5m candle and never fire on Kraken."""
    import os

    if os.environ.get("CODY_CONFIG"):
        pytest.skip("CODY_CONFIG overrides the default")
    mod = _load_ft_strategy()
    exch = Config.load(ROOT / "config" / "exchange.yaml")
    assert mod.CODY.gambler.min_change_5m == exch.gambler.min_change_5m < 0.01
    assert mod.CODY.risk.take_profit_pct == exch.risk.take_profit_pct


def test_freqtrade_strategy_uses_cody_rule():
    mod = _load_ft_strategy()
    strat = mod.CodyGambler({"stake_currency": "USD", "dry_run": True})
    df = strat.populate_indicators(_candles(), {"pair": "TEST/USD"})
    df = strat.populate_entry_trend(df, {"pair": "TEST/USD"})
    expected = gambler_entry(df["buy_pressure"], df["volume_surge"],
                             df["change_5m"], None, mod.CODY.gambler,
                             check_age=False) & (df["volume"] > 0)
    assert ((df["enter_long"] == 1) == expected).all()
    assert (df["enter_long"].iloc[400:412] == 1).any()  # the pump is seen
    assert strat.minimal_roi == {"0": mod.CODY.risk.take_profit_pct}
    names = [p["method"] for p in strat.protections]
    assert names.count("MaxDrawdown") == 2 and "StoplossGuard" in names


def test_freqtrade_stoploss_matches_cody_exit_rule():
    mod = _load_ft_strategy()
    from types import SimpleNamespace

    from freqtrade.strategy import stoploss_from_absolute

    r = mod.CODY.risk
    strat = mod.CodyGambler({"stake_currency": "USDT", "dry_run": True})
    flat = SimpleNamespace(open_rate=1.0, max_rate=1.0)
    up = SimpleNamespace(open_rate=1.0, max_rate=1.5)
    sl_flat = strat.custom_stoploss("X", flat, None, 1.0, 0.0, False)
    sl_up = strat.custom_stoploss("X", up, None, 1.4, 0.4, False)
    assert sl_flat == pytest.approx(
        stoploss_from_absolute(1.0 - r.stop_loss_pct, 1.0))
    assert sl_up == pytest.approx(
        stoploss_from_absolute(1.5 * (1 - r.trailing_stop_pct), 1.4))


def test_freqtrade_max_hold_exit_is_reachable():
    """freqtrade only calls custom_exit when use_exit_signal is True. It was
    False once, and paper trades were held for 17 hours instead of 1."""
    mod = _load_ft_strategy()
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    strat = mod.CodyGambler({"stake_currency": "USD", "dry_run": True})
    assert strat.use_exit_signal is True
    df = strat.populate_exit_trend(_candles(50), {"pair": "TEST/USD"})
    assert not df["exit_long"].any()  # the flag adds no signal exits
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    trade = SimpleNamespace(open_date_utc=t0)
    hold = timedelta(seconds=mod.CODY.risk.max_hold_s)
    assert strat.custom_exit("X", trade, t0 + hold, 1.0, 0.0) == "max_hold"
    assert strat.custom_exit("X", trade, t0 + hold / 2, 1.0, 0.0) is None


def test_freqtrade_ta_variant_only_removes_entries():
    """CodyGamblerTA = the Gambler rule AND TA-Lib (RSI, MACD, EMA)."""
    mod = _load_ft_strategy()
    meta = {"pair": "TEST/USD"}
    cfg = {"stake_currency": "USD", "dry_run": True}
    base, ta_ = mod.CodyGambler(cfg), mod.CodyGamblerTA(cfg)
    rows = _candles(900)
    a = base.populate_entry_trend(base.populate_indicators(rows.copy(), meta), meta)
    b = ta_.populate_entry_trend(ta_.populate_indicators(rows.copy(), meta), meta)
    ea, eb = a["enter_long"] == 1, b["enter_long"] == 1
    assert ea.sum() > 0
    assert not (eb & ~ea).any()
    expected = ea & (a["rsi"] <= 75) & (a["macdhist"] > 0) & (a["close"] > a["ema50"])
    assert (eb == expected).all()
    assert set(b.loc[eb, "enter_tag"]) <= {"cody_gambler_ta"}
    assert a["rsi"].iloc[:14].isna().all()  # warm-up never confirms


def test_paper_bots_run_both_strategies_on_exchange_settings():
    yaml = pytest.importorskip("yaml")
    compose = yaml.safe_load((ROOT / "paper" / "docker-compose.yml").read_text())
    bots = compose["services"]
    assert set(bots) == {"gambler", "gambler-ta"}
    strategies = set()
    for name, bot in bots.items():
        cmd = bot["command"].split()
        strategies.add(cmd[cmd.index("--strategy") + 1])
        assert bot["environment"]["CODY_CONFIG"] == "/cody/config/exchange.yaml"
        assert f"paper-{name}.sqlite" in bot["command"]
        assert all(p.startswith("127.0.0.1:") for p in bot["ports"])
    assert strategies == {"CodyGambler", "CodyGamblerTA"}
    for script in ("start.ps1", "start.sh"):
        text = (ROOT / "paper" / script).read_text()
        assert "--strategy-list CodyGambler CodyGamblerTA" in text
        assert "--remove-orphans" in text


def test_windows_launchers_run_the_start_script():
    """START.bat sits at the top of the Cody folder, so it is the first
    thing a Windows user sees; it and paper/start.bat run the same script.
    cmd.exe needs CRLF line endings in batch files."""
    for bat, target in ((ROOT / "START.bat", "%~dp0paper\\start.ps1"),
                        (ROOT / "paper" / "start.bat", "%~dp0start.ps1")):
        raw = bat.read_bytes()
        assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b""), bat
        text = raw.decode("ascii")
        assert f'-File "{target}"' in text, bat
        assert "-ExecutionPolicy Bypass" in text and "pause" in text
        # print something before PowerShell has loaded: never a blank window
        assert text.index("echo Starting") < text.index("powershell"), bat
    ps1 = (ROOT / "paper" / "start.ps1").read_text()
    # docker info runs with a time limit, and Docker Desktop is started if needed
    assert "Wait-Job $job -Timeout" in ps1 and "Docker Desktop.exe" in ps1


def test_no_docker_launchers_run_native_ps1():
    """START-WITHOUT-DOCKER and its helpers run paper/native.ps1, which
    pins the Freqtrade version, keeps dashboards on this computer only, and
    runs both strategies, with the test first."""
    cases = ((ROOT / "START-WITHOUT-DOCKER.bat", "%~dp0paper\\native.ps1\" start"),
             (ROOT / "paper" / "stop-without-docker.bat", "%~dp0native.ps1\" stop"),
             (ROOT / "paper" / "report-without-docker.bat", "%~dp0native.ps1\" report"),
             (ROOT / "paper" / "backtest-without-docker.bat",
              "%~dp0native.ps1\" backtest"))
    for bat, target in cases:
        raw = bat.read_bytes()
        assert b"\n" not in raw.replace(b"\r\n", b""), bat  # CRLF only
        text = raw.decode("ascii")
        assert f'-File "{target}' in text, bat
        assert text.index("echo ") < text.index("powershell"), bat
    ps1 = (ROOT / "paper" / "native.ps1").read_text()
    assert '$FreqtradeVersion = "2026.11"' in ps1
    assert 'FREQTRADE__API_SERVER__LISTEN_IP_ADDRESS = "127.0.0.1"' in ps1
    assert "--strategy-list CodyGambler CodyGamblerTA" in ps1
    assert 'Strategy = "CodyGambler"' in ps1 and 'Strategy = "CodyGamblerTA"' in ps1
    assert "paper-$($b.Name).sqlite" in ps1  # same databases report.py reads


def test_configs_validate_with_dashboard_secrets_in_the_environment(monkeypatch):
    """The start scripts put the dashboard password in the environment
    (paper/.env). Freqtrade merges FREQTRADE__* variables into every
    command's config, and an api_server section without "enabled" is
    invalid, so download-data and backtesting refused to run until they
    were given config.webui.json as well."""
    pytest.importorskip("freqtrade")
    import re

    from freqtrade.configuration.config_validation import validate_config_schema
    from freqtrade.configuration.environment_vars import environment_vars_to_dict
    from freqtrade.configuration.load_config import load_from_files
    from freqtrade.exceptions import ConfigurationError
    from freqtrade.misc import deep_merge_dicts

    import secrets

    # the same sizes paper/start.* generate (freqtrade wants a JWT key >= 32)
    for key, size in (("PASSWORD", 18), ("JWT_SECRET_KEY", 32), ("WS_TOKEN", 24)):
        monkeypatch.setenv(f"FREQTRADE__API_SERVER__{key}",
                           secrets.token_urlsafe(size))
    ud = ROOT / "freqtrade_user_data"

    def merged(*files):
        cfg = load_from_files([str(ud / f) for f in files])
        return deep_merge_dicts(environment_vars_to_dict(), cfg)

    validate_config_schema(merged("config.paper.json", "config.webui.json"))
    with pytest.raises(ConfigurationError):
        validate_config_schema(merged("config.paper.json"))

    # ...and every script gives both files to both commands.
    for script in ("start.ps1", "start.sh", "native.ps1"):
        text = (ROOT / "paper" / script).read_text().replace("\\\n", " ")
        commands = [line for line in text.splitlines()
                    if re.search(r"freqtrade (download-data|backtesting)|"
                                 r"gambler (download-data|backtesting)", line)
                    and not line.lstrip().startswith("#")]
        assert len(commands) == 2, (script, commands)
        assert all("config.webui.json" in c for c in commands), script


def test_freqtrade_paper_config_is_paper_only():
    import json

    cfg = json.loads((ROOT / "freqtrade_user_data" / "config.paper.json")
                     .read_text())
    assert cfg["dry_run"] is True
    assert cfg["exchange"]["key"] == "" and cfg["exchange"]["secret"] == ""
    assert cfg["exchange"]["name"] == "kraken"
    assert cfg["fee"] >= 0.004  # Kraken's real taker fee, not ccxt's old one
    # Market orders, as the backtest assumes. Limit orders at the bid were
    # cancelled after 2 minutes on nearly every momentum entry.
    for kind in ("entry", "exit", "stoploss", "force_entry", "force_exit"):
        assert cfg["order_types"][kind] == "market", kind
    assert cfg["entry_pricing"]["price_side"] == "other"
    assert cfg["exit_pricing"]["price_side"] == "other"


def test_paper_webui_config_holds_no_secrets():
    import json

    api = json.loads((ROOT / "freqtrade_user_data" / "config.webui.json")
                     .read_text())["api_server"]
    for key in ("password", "jwt_secret_key", "ws_token"):
        assert api[key].startswith("set-by-FREQTRADE__"), key


def test_paper_report_reads_freqtrade_trades(tmp_path, monkeypatch, capsys):
    import importlib.util
    import json
    import sqlite3
    import zipfile

    spec = importlib.util.spec_from_file_location(
        "paper_report", ROOT / "paper" / "report.py")
    rep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rep)
    db = tmp_path / "paper-gambler.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE trades (pair TEXT, is_open BOOLEAN, open_date "
                "DATETIME, close_date DATETIME, close_profit_abs FLOAT, "
                "close_profit FLOAT, exit_reason TEXT)")
    con.executemany("INSERT INTO trades VALUES (?,?,?,?,?,?,?)", [
        ("DOGE/USD", 0, "2026-01-01 00:00:00", "2026-01-01 01:00:00", 12.5,
         0.6, "roi"),
        ("PEPE/USD", 0, "2026-01-02 00:00:00", "2026-01-02 00:30:00", -4.0,
         -0.2, "trailing_stop_loss"),
        ("WIF/USD", 1, "2026-01-03 00:00:00", None, None, None, None),
    ])
    con.commit()
    con.close()
    bt = tmp_path / "backtest_results"
    bt.mkdir()
    name = "backtest-result-2026-01-31_00-00-00"
    (bt / ".last_result.json").write_text(
        json.dumps({"latest_backtest": f"{name}.zip"}))
    stats = {"total_trades": 40, "profit_total_abs": -15.0,
             "backtest_days": 30, "backtest_start": "2026-01-01 00:00:00",
             "backtest_end": "2026-01-31 00:00:00", "starting_balance": 1000}
    with zipfile.ZipFile(bt / f"{name}.zip", "w") as z:
        z.writestr(f"{name}.json", json.dumps(
            {"strategy": {"CodyGambler": stats}, "strategy_comparison": []}))
    monkeypatch.setattr(rep, "BOTS", {"gambler": db,
                                      "gambler-ta": tmp_path / "missing.sqlite"})
    monkeypatch.setattr(rep, "BACKTESTS", bt)
    monkeypatch.setattr(rep.load_backtest, "__defaults__", (bt,))
    assert rep.main([]) == 0
    out = capsys.readouterr().out
    assert "closed trades :     2    open now: 1" in out
    assert "$    +8.50" in out
    assert "no database yet" in out
    assert "backtest said : $   -15.00 per 30 days  (40 trades" in out
    assert "Too early to judge" in out

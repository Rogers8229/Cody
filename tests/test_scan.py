"""`cody scan`: live data through Cody's gates. Every test here is offline.

The scanner's failure mode is trusting data it does not have. These tests pin
the rule that missing or bad data can only make a token fail, and that the
scan applies the same ContractGate limits as the rest of the desk.
"""
import json
import urllib.error
from pathlib import Path

import pytest

from cody.config import Config, ConfigError
from cody.live import feeds
from cody.live.feeds import FetchError, HttpClient
from cody.live.scan import (
    Candidate,
    build_snapshot,
    evaluate,
    format_report,
    momentum_score,
    parse_mint_account,
    parse_rugcheck,
    price_impact,
    result_to_dict,
    run_scan,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = 1_800_000_000.0
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


# ---------------------------------------------------------------------------
# fixtures: the shapes the live APIs return, cut down to what is read
# ---------------------------------------------------------------------------
def pair(mint, symbol, *, price=0.05, liq=2_000_000.0, vol24=2_400_000.0,
         vol1=150_000.0, chg=(1.0, 3.0, 10.0, 25.0), buys=300, sells=200,
         age_days=30.0):
    windows = ("m5", "h1", "h6", "h24")
    return {
        "chainId": "solana", "dexId": "raydium", "pairAddress": f"PAIR_{symbol}",
        "baseToken": {"address": mint, "symbol": symbol, "name": symbol.title()},
        "priceUsd": str(price), "marketCap": 50_000_000,
        "liquidity": {"usd": liq},
        "volume": {"m5": vol1 / 12, "h1": vol1, "h6": vol24 / 4, "h24": vol24},
        "priceChange": dict(zip(windows, chg)),
        "txns": {w: {"buys": buys, "sells": sells} for w in windows},
        "pairCreatedAt": (NOW - age_days * 86400) * 1000,
    }


def mint_value(*, mint_authority=None, freeze_authority=None, decimals=6,
               extensions=None, program=TOKEN_PROGRAM):
    info = {"decimals": decimals, "mintAuthority": mint_authority,
            "freezeAuthority": freeze_authority, "supply": "1000000000000000",
            "isInitialized": True}
    if extensions is not None:
        info["extensions"] = extensions
    return {"owner": program, "data": {"parsed": {"info": info, "type": "mint"},
                                       "program": "spl-token"}}


def rug_report(holders=((2.0,),) * 10, markets=((1_000_000.0, 100.0),),
               rugged=False, dangers=()):
    """holders: (pct,) or (pct, tag) where tag 'pool' marks the AMM vault owner."""
    top = []
    for i, h in enumerate(holders):
        owner = "POOL_AUTH" if len(h) > 1 and h[1] == "pool" else f"OWNER{i}"
        top.append({"address": f"ACCT{i}", "owner": owner, "pct": h[0],
                    "insider": False})
    return {
        "topHolders": top,
        "markets": [{"pubkey": f"POOL{i}", "liquidityA": f"VA{i}",
                     "liquidityB": f"VB{i}",
                     "liquidityAAccount": {"owner": "POOL_AUTH"},
                     "lp": {"baseUSD": usd / 2, "quoteUSD": usd / 2,
                            "lpLockedPct": locked}}
                    for i, (usd, locked) in enumerate(markets)],
        "knownAccounts": {"LOCKER1": {"type": "LOCKER", "name": "lock"}},
        "risks": [{"level": "danger", "name": d} for d in dangers],
        "rugged": rugged, "score_normalised": 1, "totalHolders": 50_000,
    }


def jup_record(mint, symbol, organic=0.15):
    return {"id": mint, "symbol": symbol, "holderCount": 42_000,
            "organicScore": 80.0,
            "stats24h": {"buyVolume": 500_000, "sellVolume": 500_000,
                         "buyOrganicVolume": 1_000_000 * organic / 2,
                         "sellOrganicVolume": 1_000_000 * organic / 2}}


def judge(cfg=None, *, pair_kw=None, mint_kw=None, holders="clean",
          exit_impact=0.005):
    """Build one candidate from fixtures and run it through the gates."""
    cfg = cfg or Config()
    c = Candidate.from_pairs("MINT", [pair("MINT", "AAA", **(pair_kw or {}))],
                             {"test"}, NOW)
    c.mint_info = (parse_mint_account(mint_value(**(mint_kw or {})))
                   if mint_kw is not False else None)
    c.holders = (parse_rugcheck(rug_report()) if holders == "clean"
                 else holders)
    c.exit_impact = exit_impact
    c.snapshot, why = build_snapshot(c, cfg, NOW)
    c.notes.extend(why)
    return c, evaluate(c, cfg)


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------
def test_parse_mint_account_reads_authorities_and_extension_risks():
    clean = parse_mint_account(mint_value())
    assert clean.mint_authority is None and clean.freeze_authority is None
    assert clean.extension_risks == ()

    metadata_only = parse_mint_account(mint_value(program=TOKEN_2022, extensions=[
        {"extension": "metadataPointer", "state": {"authority": None}},
        {"extension": "tokenMetadata", "state": {"name": "x"}}]))
    assert metadata_only.extension_risks == ()

    risky = parse_mint_account(mint_value(program=TOKEN_2022, extensions=[
        {"extension": "permanentDelegate", "state": {"delegate": "DELEGATE"}},
        {"extension": "transferFeeConfig", "state": {
            "transferFeeConfigAuthority": None,
            "olderTransferFee": {"transferFeeBasisPoints": 0},
            "newerTransferFee": {"transferFeeBasisPoints": 250}}}]))
    assert len(risky.extension_risks) == 2

    switchable_fee = parse_mint_account(mint_value(program=TOKEN_2022, extensions=[
        {"extension": "transferFeeConfig", "state": {
            "transferFeeConfigAuthority": "ADMIN",
            "newerTransferFee": {"transferFeeBasisPoints": 0}}}]))
    assert switchable_fee.extension_risks == ("transfer fee can be switched on",)

    assert parse_mint_account(None) is None
    assert parse_mint_account({"owner": "x", "data": ["", "base64"]}) is None


def test_holder_concentration_excludes_pools_and_lockers():
    report = rug_report(holders=[(30.0, "pool"), (8.0,), (6.0,), (5.0,)])
    report["topHolders"].append({"address": "ACCTL", "owner": "LOCKER1",
                                 "pct": 20.0})
    view = parse_rugcheck(report)
    assert view.top10_pct == pytest.approx(0.19)  # 8 + 6 + 5; pool and locker out


def test_lp_locked_share_is_weighted_by_pool_liquidity():
    view = parse_rugcheck(rug_report(markets=[(600_000.0, 100.0),
                                              (400_000.0, 0.0)]))
    assert view.lp_locked_share == pytest.approx(0.60)
    assert view.lp_total_usd == pytest.approx(1_000_000.0)
    assert parse_rugcheck(rug_report(markets=[])).lp_locked_share is None


def test_price_impact_parses_jupiter_fraction():
    assert price_impact({"outAmount": "1", "priceImpactPct": "0.0123"}) == 0.0123
    assert price_impact({"error": "TOKEN_NOT_TRADABLE"}) is None


# ---------------------------------------------------------------------------
# gates
# ---------------------------------------------------------------------------
def test_clean_token_passes_every_gate():
    _, verdict = judge()
    assert verdict.passed, verdict.reasons


@pytest.mark.parametrize("kwargs, expect", [
    (dict(mint_kw=dict(mint_authority="MINTER")), "mint authority"),
    (dict(mint_kw=dict(freeze_authority="FREEZER")), "honeypot"),
    (dict(mint_kw=dict(program=TOKEN_2022, extensions=[
        {"extension": "permanentDelegate", "state": {"delegate": "D"}}])),
     "honeypot"),
    (dict(holders=parse_rugcheck(rug_report(holders=[(40.0,)]))), "top-10"),
    (dict(holders=parse_rugcheck(rug_report(markets=[(1e6, 10.0)]))), "LP"),
    (dict(holders=parse_rugcheck(rug_report(rugged=True))), "honeypot"),
    (dict(exit_impact=0.05), "sell moves price"),
    (dict(pair_kw=dict(liq=10_000.0)), "liquidity"),
])
def test_each_failure_rejects_with_a_reason(kwargs, expect):
    _, verdict = judge(**kwargs)
    assert not verdict.passed
    assert any(expect in r for r in verdict.reasons), verdict.reasons


def test_scan_fails_closed_on_missing_data():
    """No chain read, no Rugcheck, no quote: every unknown fails its gate."""
    c, verdict = judge(mint_kw=False, holders=None, exit_impact=None)
    assert not verdict.passed
    joined = " | ".join(verdict.reasons)
    for expect in ("mint authority", "honeypot", "LP", "top-10",
                   "no exit quote"):
        assert expect in joined, joined
    assert c.snapshot.top10_holder_pct == 1.0


def test_scan_gates_come_from_the_risk_config():
    """One definition of a safe token: loosen `risk`, and the scan follows."""
    holders = parse_rugcheck(rug_report(holders=[(30.0,)]))
    assert not judge(holders=holders)[1].passed
    cfg = Config()
    cfg.risk.max_top10_holder_pct = 0.35
    assert judge(cfg, holders=holders)[1].passed


def test_age_policy_lifts_only_the_launch_window():
    cfg = Config()
    assert judge(cfg, pair_kw=dict(age_days=400))[1].passed
    cfg.scan.max_token_age_s = cfg.risk.max_token_age_s  # Gambler window
    _, verdict = judge(cfg, pair_kw=dict(age_days=400))
    assert not verdict.passed and any("age" in r for r in verdict.reasons)


def test_momentum_score_is_bounded_and_orders_by_strength():
    hot = Candidate.from_pairs("A", [pair("A", "HOT", chg=(2, 10, 40, 80),
                                          vol1=300_000, buys=700, sells=300)],
                               set(), NOW)
    hot.jup = jup_record("A", "HOT", organic=0.30)
    cold = Candidate.from_pairs("B", [pair("B", "COLD", chg=(0, -1, -5, -10),
                                           vol1=20_000, buys=200, sells=400)],
                                set(), NOW)
    assert 0.0 <= momentum_score(cold) < momentum_score(hot) <= 1.0


# ---------------------------------------------------------------------------
# the pipeline, end to end, offline
# ---------------------------------------------------------------------------
class FakeClient:
    """Routes URL substrings to canned JSON. Unknown URLs raise FetchError."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get_json(self, url):
        return self._route(url, None)

    def post_json(self, url, payload):
        return self._route(url, payload)

    def _route(self, url, payload):
        self.calls.append(url)
        for key, resp in self.routes.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp(url, payload) if callable(resp) else resp
        raise FetchError(f"no route for {url}")


def _routes(pairs, mints, reports, impacts, jup_top=(), jup_search=(),
            trending=()):
    def dex(url, _):
        wanted = url.rsplit("/", 1)[1].split(",")
        return [p for p in pairs if p["baseToken"]["address"] in wanted]

    def rpc(_, payload):
        return {"result": {"value": [mints.get(m) for m in payload["params"][0]]}}

    def rug(url, _):
        mint = url.split("/tokens/")[1].split("/")[0]
        if mint not in reports:
            raise FetchError("api.rugcheck.xyz: HTTP 404")
        return reports[mint]

    def quote(url, _):
        mint = url.split("inputMint=")[1].split("&")[0]
        return {"outAmount": "1", "priceImpactPct": str(impacts[mint])}

    return {
        "/swap/v1/quote": quote,
        "tokens/v2/search": list(jup_search),
        "tokens/v2/toptrending/1h": list(jup_top),
        "tokens/v2/top": [],
        "trending_pools?duration=6h": {"data": list(trending)},
        "trending_pools": {"data": []},
        "token-boosts": [],
        "tokens/v1/solana/": dex,
        "api.rugcheck.xyz": rug,
        "api.mainnet-beta.solana.com": rpc,
    }


def test_run_scan_end_to_end_offline(tmp_path):
    good, bad = "GOODMINT", "BADMINT"
    client = FakeClient(_routes(
        pairs=[pair(good, "GOOD"), pair(bad, "BAD", chg=(5, 20, 60, 90))],
        mints={good: mint_value(), bad: mint_value(freeze_authority="FRZ")},
        reports={good: rug_report(), bad: rug_report()},
        impacts={good: 0.004, bad: 0.006},
        jup_top=[jup_record(good, "GOOD")],
        jup_search=[jup_record(bad, "BAD")],
        trending=[{"relationships": {"base_token": {"data": {
            "id": f"solana_{bad}"}}}}],
    ))
    result = run_scan(Config(), client=client, equity=10_000.0, now=NOW)

    assert result.discovered == 2 and not result.errors
    assert [c.symbol for c in result.passed] == ["GOOD"]
    assert [c.symbol for c in result.rejected] == ["BAD"]
    bad_c = result.rejected[0]
    assert any("honeypot" in r for r in bad_c.verdict.reasons)
    assert any("freeze authority" in n for n in bad_c.notes)
    # sizing comes from Cody's own rule, and a reject gets no size at all
    assert result.passed[0].max_notional_usd == pytest.approx(200.0)
    assert bad_c.max_notional_usd == 0.0

    payload = json.loads(json.dumps(result_to_dict(result)))
    assert payload["passed"] == 1 and payload["candidates"][0]["symbol"] == "GOOD"
    # a rejected GateResult is falsy: its reasons must still reach the output
    assert "honeypot detected" in payload["candidates"][1]["reasons"]
    text = format_report(result)
    bad_line = next(line for line in text.splitlines() if line.lstrip().startswith("BAD"))
    assert "honeypot detected" in bad_line and "freeze authority" in bad_line


def test_explicit_mints_skip_discovery_and_prefilter():
    thin = "THINMINT"
    client = FakeClient(_routes(
        pairs=[pair(thin, "THIN", liq=30_000.0, vol24=5_000.0)],
        mints={thin: mint_value()}, reports={thin: rug_report()},
        impacts={thin: 0.15},
    ))
    result = run_scan(Config(), client=client, mints=[thin], now=NOW)
    assert not any("toptrending" in u or "trending_pools" in u
                   for u in client.calls)
    assert len(result.candidates) == 1  # checked despite failing the prefilter
    assert any("sell moves price" in r
               for r in result.candidates[0].verdict.reasons)


def test_dead_sources_are_reported_not_fatal():
    good = "GOODMINT"
    routes = _routes(pairs=[pair(good, "GOOD")], mints={good: mint_value()},
                     reports={}, impacts={good: 0.004},
                     jup_top=[jup_record(good, "GOOD")])
    for key in ("trending_pools?duration=6h", "trending_pools"):
        routes[key] = FetchError("api.geckoterminal.com: HTTP 503")
    result = run_scan(Config(), client=FakeClient(routes), now=NOW)
    assert any("geckoterminal" in e for e in result.errors)
    c = result.candidates[0]
    assert not c.verdict.passed  # no Rugcheck report: holders and LP fail
    assert any("rugcheck unavailable" in n for n in c.notes)


# ---------------------------------------------------------------------------
# HTTP client: retries, host breaker, per-host spacing
# ---------------------------------------------------------------------------
class ScriptedClient(HttpClient):
    def __init__(self, outcomes, **kw):
        self.waits = []
        self.now = 0.0
        super().__init__(sleep=self._sleep, clock=lambda: self.now, **kw)
        self.outcomes = list(outcomes)
        self.sent = 0

    def _sleep(self, s):
        self.waits.append(s)
        self.now += s

    def _send(self, url, body):
        self.sent += 1
        out = self.outcomes.pop(0)
        if isinstance(out, int):
            raise urllib.error.HTTPError(url, out, "err", None, None)
        return out


def test_http_client_retries_rate_limits_then_succeeds():
    c = ScriptedClient([429, 503, {"ok": True}], backoff_s=1.0)
    assert c.get_json("https://api.example.com/x") == {"ok": True}
    assert c.sent == 3
    assert 1.0 in c.waits and 2.0 in c.waits  # exponential backoff


def test_http_client_does_not_retry_client_errors():
    c = ScriptedClient([404])
    with pytest.raises(FetchError, match="HTTP 404"):
        c.get_json("https://api.example.com/x")
    assert c.sent == 1


def test_http_client_marks_a_dead_host_down():
    c = ScriptedClient([500] * 8, retries=1, host_failure_limit=2)
    for _ in range(2):
        with pytest.raises(FetchError):
            c.get_json("https://api.example.com/x")
    sent = c.sent
    with pytest.raises(FetchError, match="marked down"):
        c.get_json("https://api.example.com/x")
    assert c.sent == sent  # no further request to a host that is down


def test_http_client_spaces_calls_per_host():
    c = ScriptedClient([{}, {}, {}])
    c.get_json("https://api.geckoterminal.com/a")
    c.get_json("https://api.geckoterminal.com/b")
    c.get_json("https://api.dexscreener.com/c")  # other host: no wait
    assert c.waits == [pytest.approx(feeds.HOST_MIN_INTERVAL_S["api.geckoterminal.com"])]


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
def test_scan_config_loads_and_validates():
    cfg = Config.load(ROOT / "config" / "default.yaml")
    assert cfg.scan.exit_test_usd == 10_000
    assert cfg.scan.max_token_age_s is None
    for bad in ({"max_exit_impact_pct": 0}, {"max_token_age_s": -1},
                {"rpc_url": "http://insecure"}, {"max_deep_checks": 0},
                {"surprise": 1}):
        with pytest.raises(ConfigError):
            Config.from_dict({"scan": bad})

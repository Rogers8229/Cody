# Grok Bot for Solana Memecoins: 6 AI Agents to Catch the Moves and Dodge the Rugs + Full Code

By CHAIN (@x_cha1n) — https://x.com/x_cha1n/status/2124850457864507671

## 42 trades · 20 long · 22 short · 4x · 15.11 → 22.11.2026

---

$101 → $7,007.

Same week. Same 15 memecoins. Just holding: $101 → $92.

[image]

Every single coin closed red. The money wasn't in the coins. It was in the moves.

Off the chart it was worse. 128,090 memecoins launched since mid-August. 175 are still alive. 0.14%.

So I built a bot that never asks "will it pump?"

It asks one thing: "how does this coin kill me?"

6 Grok agents. One threat each. Any of them can say no. None of them can buy alone.

Inside:

1. what the bot is and what it's for, in 1 minute

1. the 2026 meta in 9 numbers (#4 breaks the most popular "safety" signal)

1. the 6 agents: name, job, when each one kills a trade

1. the question the bot must answer before every buy (§4)

1. 60-second pre-ape checklist (§6), works without the bot

1. all 42 trades (§7), best one +30.0% in 4 hours

1. full code, 8 files, paper mode

📍 Bookmark: code and checklist are below. Follow @x_cha1n

---

## 1. What the bot is and what it's for

A Grok-powered risk desk for new Solana memecoins. It scans fresh launches, checks each one on-chain and on X, and returns BUY or PASS on a paper book.

What it's for:

1. filter the 99.86% of launches that die: rugs, bundles, snipers, fake liquidity, paid shills

1. second opinion before you ape: a verdict plus one named risk

1. exit discipline: a guard that leaves without hesitation

1. a ledger: see which threat costs you most, tune one number

Not a signal group, not a pump predictor, no profit promise. No wallet, no keys.

[image]

First, why every "no" is worth more than any "yes" in 2026:

---

## 2. The 2026 meta in 9 numbers

1. 0.14% survive. 175 of 128,090 launches still had $50k+ liquidity and $10k+ daily volume on Nov 18. (DegenPass, Nov 19)

1. 72% go silent in a week. Of 45,317 Solana launches (Sep–Oct), 71.7% had no trade for 7+ days. 0.4% ever reached a $1M pool.

1. Survivors still bleed. Tokens under 7 days with $50k+ liquidity: median −75% next week, 1 in 5 dead.

1. LP spike = warning. Pools up 20%+ in a day → median −24% next week vs −10% for the rest. Liquidity added to be sold into.

1. Trust score = 7x fewer deaths. 7-day death rate 7.3% (low trust) vs 1% (high).

1. Snipers buy blocks 1–5. Bundlers pack deploy + multi-wallet buys into one Jito bundle.

1. Copying smart money barely works. WWW '26, 6,000+ memes: smart wallets ~14%/trade, copiers ~3%. Bundle, bump and comment bots everywhere. Only a team of LLM agents, one check each, gave copiers a positive average.

1. The crowd is copy-trading. FOMO went from 17% to ~46% of Solana terminal volume (Jun → Aug). Same coin, same second, more exit liquidity.

1. Memes sell the event. TRUMP: −18.6% a week after the May 2025 dinner, lower again after the April 2026 lunch, ~99% off the high.


Also live since 2026: launchpads burn LP at graduation and let creators revoke authority (Launchpad 2.0).

Takeaway: with 99.86% dying, every "no" beats any "yes". LP growth, buy counts and "smart money bought" can all be faked.

[image]

📍 Checkpoint #1: the whole 2026 meta on one screen. Save it.

Nine numbers. Here's who hunts each threat.

---

## 3. The 6 agents

1. RUG — contract & bundle check (code) Kills the coin if: mint or freeze authority is open, LP < 95% burned/locked, linked wallet networks found, top 10 hold > 30%, dev holds > 3%.

2. SNIPER — launch-timing check (code) Kills if: coin is younger than 20 min (snipers still selling) or flagged early wallets still sit on > 10% of supply.

3. LIQUIDITY — pool & volume check (code) Kills if: liquidity < $40k or < 8% of FDV, LP jumped 20%+ fast, < 150 trades/hour, volume > 3x liquidity (churn bots).

4. NARRATIVE — live X scan (Grok + x_search) Reports: the story, its stage (early / peak / rotating out), shill pattern (organic / KOL cluster / paid / bot replies), dated catalysts in 48h, dev red flags. Quotes evidence.

5. COURT — final judge (Grok) Must name how the coin most likely kills a buyer in 24h. BUY only if the narrative is early, the shilling is organic and that death isn't visible yet. Otherwise PASS.

6. EXIT GUARD — position watcher (code, every 15s) Exits on: LP −15%, −12% in 5 min, −18% stop, 25% trail after taking half at +60%, 24h time stop.

Agents 1–3 and 6 are plain code: free, instant, no hallucinations. Grok only sees coins that survived 1–3.

[image]

📍 Send these 6 to the friend who apes every CA in the group chat.

Six agents is not the trick. The trick is how they decide.

---

## 4. The rule

One veto kills. No vote, no override. One open mint authority outweighs any number of bullish signals.

Before any BUY, Court must answer:

One veto kills. No vote, no override. One open mint authority outweighs any number of bullish signals.

Visible in the facts or can't be named → PASS. The answer is logged: after a week you check whether Court was right.

PASS is the default. Most days the desk buys almost nothing.

[image]

That rule came out of the data. So did these five. #1 is the one people hate.

---

## 5. Five rules most bots break

1. Skip the first 20 minutes. Snipers sell there. Their exit is your entry.

1. LP jumped fast → veto. See #4 above.

1. 3 sightings before judging. Most rugs don't last 3 scans.

1. 24h time stop. Young memes drop a median 75% the next week.

1. Dated catalyst → PASS. Listing, unlock, holder event: the crowd is lined up to sell.

[image]

Now make it 60 seconds you can run by hand on any coin.

---

## 6. 60-second pre-ape checklist

Screenshot this.

[image]

```
[ ] mint + freeze revoked
[ ] LP burned/locked 95%+
[ ] top10 < 30%, dev < 3%
[ ] older than 20 min
[ ] liquidity > $40k and > 8% of FDV
[ ] LP did NOT jump 20%+ in the last hour
[ ] 150+ trades/1h, volume < 3x liquidity
[ ] X: real people arguing, not 20 accounts posting the CA in 5 min
[ ] no listing / unlock / holder event in 48h
[ ] you can say how it kills you

one "no" = no trade
```

Now the payoff: the week itself, all 42 trades.

---

## 7. All 42 trades


```
 #  DAY  TIME (UTC)   COIN      SIDE   TRADE    BALANCE
 1  Sun 15.11 00:00  SPX       LONG   +21.9%  $   123.11
 2  Sun 15.11 04:00  SPX       SHORT  +10.4%  $   135.95
 3  Sun 15.11 08:00  PEPE      LONG    +9.8%  $   149.34
 4  Sun 15.11 12:00  PEPE      SHORT   +8.6%  $   162.15
 5  Sun 15.11 16:00  PENGU     LONG    +5.6%  $   171.25
 6  Sun 15.11 20:00  TURBO     LONG    +7.4%  $   183.89
 7  Mon 16.11 00:00  POPCAT    SHORT   +7.4%  $   197.44
 8  Mon 16.11 04:00  FARTCOIN  SHORT   +6.4%  $   210.06
 9  Mon 16.11 08:00  POPCAT    SHORT   +5.6%  $   221.84
10  Mon 16.11 12:00  FLOKI     LONG    +5.2%  $   233.44
11  Mon 16.11 16:00  BOME      LONG   +13.0%  $   263.75
12  Mon 16.11 20:00  PENGU     SHORT   +3.8%  $   273.88
13  Tue 17.11 00:00  BONK      LONG    +9.9%  $   301.04
14  Tue 17.11 04:00  NEIRO     SHORT   +4.5%  $   314.61
15  Tue 17.11 08:00  FLOKI     SHORT   +3.8%  $   326.69
16  Tue 17.11 12:00  PENGU     SHORT  +19.1%  $   389.23
17  Tue 17.11 16:00  PENGU     LONG   +24.6%  $   484.90
18  Tue 17.11 20:00  SPX       LONG   +19.5%  $   579.55
19  Wed 18.11 00:00  PENGU     SHORT  +12.7%  $   653.37
20  Wed 18.11 04:00  MOODENG   LONG   +11.5%  $   728.78
21  Wed 18.11 08:00  BOME      SHORT   +6.8%  $   778.48
22  Wed 18.11 12:00  FARTCOIN  SHORT   +9.6%  $   853.60
23  Wed 18.11 16:00  NEIRO     SHORT   +6.7%  $   911.02
24  Wed 18.11 20:00  TURBO     LONG    +4.3%  $   949.89
25  Thu 19.11 00:00  FARTCOIN  LONG    +8.9%  $ 1,034.38
26  Thu 19.11 04:00  NEIRO     SHORT   +5.7%  $ 1,092.95
27  Thu 19.11 08:00  PEPE      LONG   +11.2%  $ 1,215.77
28  Thu 19.11 12:00  PEPE      SHORT  +13.7%  $ 1,381.78
29  Thu 19.11 16:00  MOODENG   LONG    +5.1%  $ 1,452.57
30  Thu 19.11 20:00  PEPE      SHORT   +4.1%  $ 1,511.98
31  Fri 20.11 00:00  PEPE      SHORT  +13.1%  $ 1,710.47
32  Fri 20.11 04:00  FARTCOIN  SHORT   +5.8%  $ 1,810.20
33  Fri 20.11 08:00  SPX       SHORT  +30.0%  $ 2,353.55
34  Fri 20.11 12:00  NEIRO     SHORT  +27.0%  $ 2,988.61
35  Fri 20.11 16:00  MOODENG   LONG    +6.2%  $ 3,173.05
36  Fri 20.11 20:00  SPX       LONG   +15.6%  $ 3,668.68
37  Sat 21.11 00:00  PEPE      SHORT  +22.5%  $ 4,492.59
38  Sat 21.11 04:00  MEW       LONG    +5.8%  $ 4,750.94
39  Sat 21.11 08:00  SPX       LONG    +7.3%  $ 5,098.75
40  Sat 21.11 12:00  POPCAT    LONG   +20.3%  $ 6,132.63
41  Sat 21.11 16:00  BOME      SHORT   +5.3%  $ 6,458.46
42  Sat 21.11 20:00  SPX       LONG    +8.5%  $ 7,007.53
```

$101 → $7,007. Holding: $101 → $92.45.

[image]

📍 Repost: most people saw only red last week. This is what moved inside it.

Want the desk itself? Everything below is the build.

---

## 8. Setup

```
export XAI_API_KEY="xai-..."          # console.x.ai → API Keys (windows: setx)
pip install requests openai pydantic  # python 3.10+
```

Rugcheck and DexScreener: free, no key. No wallet, no private key. Paper book only.

📍 Checkpoint #2: code starts here. Save it before it's lost in your feed.

---

## 9. The code

8 files. Paste the article into your coding agent and say "build it".

Build prompt for your coding agent:

```
Build the desk from this article: 8 files, same names, paper mode,
no wallet or keys. Run on mock data first and show ledger.py output.
Don't change config.py thresholds without asking me.
```

## config.py

```python
# config.py -- every threshold lives here. change numbers here, nowhere else
MODEL = "grok-4.7"            # check console.x.ai for the current name
TICKET_USD = 20               # flat paper ticket, never sized by conviction
MAX_OPEN = 3                  # open positions at once
SCAN_EVERY_S = 60             # desk loop
GUARD_EVERY_S = 15            # exit guard loop, faster on purpose
MIN_SIGHTINGS = 3             # a coin must be seen in 3 scans before it can be judged

RUG    = {"max_risk_score": 40, "min_lp_locked_pct": 95,          # contract + LP
          "max_insider_nets": 0, "max_top10_pct": 30, "max_creator_pct": 3}  # bundles
SNIPER = {"min_age_min": 20, "max_age_min": 72 * 60, "max_insider_hold_pct": 10}
LIQ    = {"min_usd": 40_000, "min_lp_to_fdv": 0.08, "max_jump_pct": 20,
          "min_trades_1h": 150, "max_vol_to_liq_1h": 3.0}         # real pool, real crowd
EXIT   = {"stop_pct": -18, "flash_5m_pct": -12, "lp_drop_pct": 15,
          "take_half_pct": 60, "trail_pct": 25, "max_hold_h": 24}
```

## facts.py

```python
# facts.py -- fetch and trim. no model, no opinions in this file
import time, requests

RC = "https://api.rugcheck.xyz/v1/tokens"
DS = "https://api.dexscreener.com"


def new_solana_tokens() -> list[str]:
    r = requests.get(f"{DS}/token-profiles/latest/v1", timeout=15)
    r.raise_for_status()
    return [t["tokenAddress"] for t in r.json() if t.get("chainId") == "solana"]


def chain(mint: str) -> dict:
    """On-chain safety facts from rugcheck. Field names drift: print one raw report first."""
    r = requests.get(f"{RC}/{mint}/report", timeout=15)
    r.raise_for_status()
    d = r.json()
    tok = d.get("token") or {}
    holders = d.get("topHolders") or []
    supply = tok.get("supply") or 0
    return {
        "symbol": (d.get("tokenMeta") or {}).get("symbol"),
        "risk_score": d.get("score_normalised"),
        "danger": [x.get("name") for x in d.get("risks") or [] if x.get("level") == "danger"],
        "mint_open": bool(tok.get("mintAuthority")),
        "freeze_open": bool(tok.get("freezeAuthority")),
        "lp_locked_pct": d.get("lpLockedPct"),
        "top10_pct": round(sum(h.get("pct", 0) for h in holders[:10]), 1),
        "insider_hold_pct": round(sum(h.get("pct", 0) for h in holders if h.get("insider")), 1),
        "insider_nets": len(d.get("insiderNetworks") or []),
        "creator_pct": round(100 * (d.get("creatorBalance") or 0) / supply, 2) if supply else None,
    }


def market(mint: str) -> dict | None:
    r = requests.get(f"{DS}/latest/dex/tokens/{mint}", timeout=15)
    r.raise_for_status()
    pairs = [p for p in r.json().get("pairs") or [] if p.get("chainId") == "solana"]
    if not pairs:
        return None
    p = max(pairs, key=lambda x: (x.get("liquidity") or {}).get("usd") or 0)
    h1 = (p.get("txns") or {}).get("h1") or {}
    born = p.get("pairCreatedAt")
    return {
        "price": float(p["priceUsd"]),
        "liq": (p.get("liquidity") or {}).get("usd") or 0,
        "fdv": p.get("fdv") or 0,
        "vol_1h": (p.get("volume") or {}).get("h1") or 0,
        "buys_1h": h1.get("buys") or 0, "sells_1h": h1.get("sells") or 0,
        "chg_5m": (p.get("priceChange") or {}).get("m5") or 0,
        "age_min": round((time.time() * 1000 - born) / 60000) if born else None,
    }
```

Rugcheck renames fields. Print one raw report before trusting insider, creatorBalance, insiderNetworks.

## agents.py — RUG, SNIPER, LIQUIDITY

```python
# agents.py -- three rule agents. each one answers ONE question: "how does this coin kill me?"
# return None = no threat found, return a string = VETO with the reason
from config import RUG, SNIPER, LIQ


def rug_agent(c, m, hist):
    """contract traps + bundled supply: the two ways the dev takes everything"""
    if c["risk_score"] is None:                   return "no_safety_report"
    if c["mint_open"]:                            return "mint_open: dev can print supply"
    if c["freeze_open"]:                          return "freeze_open: dev can freeze your tokens"
    if c["danger"]:                               return "danger: " + c["danger"][0]
    if c["risk_score"] > RUG["max_risk_score"]:   return f"risk_score {c['risk_score']}"
    if (c["lp_locked_pct"] or 0) < RUG["min_lp_locked_pct"]:
        return f"lp only {c['lp_locked_pct']}% locked/burned: pull risk"
    if c["insider_nets"] > RUG["max_insider_nets"]:
        return f"{c['insider_nets']} linked wallet networks: bundled launch"
    if c["top10_pct"] > RUG["max_top10_pct"]:
        return f"top10 hold {c['top10_pct']}%"
    if (c["creator_pct"] or 0) > RUG["max_creator_pct"]:
        return f"dev still holds {c['creator_pct']}%"


def sniper_agent(c, m, hist):
    if m["age_min"] is None or m["age_min"] < SNIPER["min_age_min"]:
        return "too young: snipers have not sold yet, their exit is your entry"
    if m["age_min"] > SNIPER["max_age_min"]:
        return "too old for this desk"
    if c["insider_hold_pct"] > SNIPER["max_insider_hold_pct"]:
        return f"flagged early wallets still sit on {c['insider_hold_pct']}%: overhang"


def liquidity_agent(c, m, hist):
    """thin pool, pool pumped to sell into, or volume painted by bots"""
    if m["liq"] < LIQ["min_usd"]:                 return f"liq ${m['liq']:,.0f}"
    if m["fdv"] and m["liq"] / m["fdv"] < LIQ["min_lp_to_fdv"]:
        return f"liq is {m['liq'] / m['fdv']:.0%} of fdv: one wallet can crater it"
    first = hist[0]["liq"]                        # oldest snapshot we hold for this coin
    if first and (m["liq"] / first - 1) * 100 > LIQ["max_jump_pct"]:
        return f"liq jumped {100 * (m['liq'] / first - 1):.0f}% fast: added to sell into"
    trades = m["buys_1h"] + m["sells_1h"]
    if trades < LIQ["min_trades_1h"]:             return f"{trades} trades/1h: nobody is here"
    if m["vol_1h"] / m["liq"] > LIQ["max_vol_to_liq_1h"]:
        return "volume 3x+ liquidity in 1h: churn bots"


RULE_AGENTS = [rug_agent, sniper_agent, liquidity_agent]


def run_rules(c, m, hist) -> dict:
    return {a.__name__: a(c, m, hist) for a in RULE_AGENTS}
```

## grok.py

```python
# grok.py -- the only file that holds the key and talks to xAI
import os, json
from openai import OpenAI
from config import MODEL

_client = None


def ask(system: str, payload: dict, schema, x_from: str | None = None):
    """JSON in, typed object out. x_from turns on live X search from that date."""
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.environ["XAI_API_KEY"], base_url="https://api.x.ai/v1")
    r = _client.responses.parse(
        model=MODEL, temperature=0,
        input=[{"role": "system", "content": system},
               {"role": "user", "content": json.dumps(payload)}],
        tools=[{"type": "x_search", "from_date": x_from}] if x_from else [],
        text_format=schema,
    )
    if r.output_parsed is None:
        raise ValueError("grok returned nothing parsable")
    return r.output_parsed
```

## prompts.py — NARRATIVE, COURT

```python
# prompts.py -- the two Grok agents and their answer shapes
from typing import Literal
from pydantic import BaseModel


class Narrative(BaseModel):
    narrative: str                       # what the coin is "about", in 5 words
    stage: Literal["early", "peak", "rotating_out", "dead", "unclear"]
    rotating_to: str                     # what the crowd is moving to, or ""
    shill: Literal["organic", "kol_cluster", "paid", "bot_replies", "none"]
    catalyst_48h: str                    # dated event (listing, holder dinner, unlock) in 48h, or ""
    launched_by_agent: bool              # coin deployed/run by an AI agent account
    dev_flags: list[str]                 # fresh account, deleted posts, past rugs...
    evidence: list[str]                  # short quotes or post links, max 5


class Ruling(BaseModel):
    verdict: Literal["BUY", "PASS"]
    likely_death: str                    # the way THIS coin most likely kills a buyer
    why: str
    confidence: float


NARRATIVE_PROMPT = """
You are NARRATIVE. Search X for the given Solana memecoin (ticker AND mint).
Answer only from posts you actually find. If you find little, stage="unclear".

1. NARRATIVE: what is the story people repeat? Is it the meta of this week,
   or last week's meta? If attention is moving to another story, name it.
2. SHILL PATTERN: many accounts posting the same CA within minutes,
   KOLs posting at the same time, replies that read like bots, or "#ad" /
   paid disclosure = not organic. Real people arguing = organic.
3. CATALYST: a dated event in the next 48h (listing, unlock, holder event,
   "dinner", airdrop snapshot). Memes usually sell the event, not buy it.
4. AGENT: is the coin launched or run by an AI agent account? Say so.
5. DEV: account age, renamed account, deleted posts, links to earlier
   launches that died fast.
Never predict price. Never invent a post. Quote evidence.
"""

COURT_PROMPT = """
You are COURT. Every rule agent already said "no threat found". That is not
a reason to buy. Most coins that pass rules still go to zero within a week.

You get: chain facts, market facts, the narrative report.
Answer one question first: how does THIS coin most likely kill a buyer in
the next 24h? Then decide.

BUY only if all three hold:
- narrative stage is "early" or "peak", not "rotating_out"
- shill pattern is "organic"
- you can name the death and it is NOT already visible in the facts
PASS always if catalyst_48h is set: the crowd is already waiting to sell it.
Otherwise PASS. PASS is the normal answer. You never size, you never set targets.
"""
```

NARRATIVE reads live X (3 days) and must quote evidence. COURT never sees X, only reports: the judge stays away from the hype.

## guard.py — EXIT GUARD

```python
# guard.py -- EXIT GUARD. watches open paper positions. it never asks Grok, it just leaves
import time
from config import EXIT
from facts import market
import ledger


def check(pos: dict) -> str | None:
    """pos = {mint, symbol, entry, entry_liq, peak, opened, half_taken}. returns exit reason or None"""
    m = market(pos["mint"])
    if m is None:
        return "pair_gone: liquidity removed"
    p = m["price"]
    pos["peak"] = max(pos["peak"], p)
    pnl = (p / pos["entry"] - 1) * 100
    pos["last"] = p
    if (1 - m["liq"] / pos["entry_liq"]) * 100 > EXIT["lp_drop_pct"]:
        return f"lp_pull: liquidity -{(1 - m['liq'] / pos['entry_liq']) * 100:.0f}%"
    if m["chg_5m"] <= EXIT["flash_5m_pct"]:
        return f"flash_dump: {m['chg_5m']}% in 5m"
    if pnl <= EXIT["stop_pct"]:
        return f"stop: {pnl:.0f}%"
    if not pos["half_taken"] and pnl >= EXIT["take_half_pct"]:
        pos["half_taken"] = True                         # book half, let the rest ride
        ledger.log(pos["mint"], pos["symbol"], "HALF", reason="take_half", price=p, pnl_pct=round(pnl, 1))
    if pos["half_taken"] and p < pos["peak"] * (1 - EXIT["trail_pct"] / 100):
        return f"trail: {EXIT['trail_pct']}% off peak"
    if time.time() - pos["opened"] > EXIT["max_hold_h"] * 3600:
        return "time: young memes bleed after day one"
    return None


def sweep(book: dict):
    for mint, pos in list(book.items()):
        try:
            why = check(pos)
        except Exception as e:
            print("guard error", mint, e); continue
        if why:
            pnl = (pos.get("last", pos["entry"]) / pos["entry"] - 1) * 100
            ledger.log(mint, pos["symbol"], "EXIT", "guard", why, pos.get("last", ""), round(pnl, 1))
            print(f"EXIT {pos['symbol']} {why} {pnl:+.1f}%")
            del book[mint]
```

No model calls. At LP −15% there's no time to ask.

## ledger.py

```python
# ledger.py -- every decision, every veto, every exit. the desk learns from this file only
import csv, os, time
from collections import Counter

FILE = "ledger.csv"
COLS = ["ts", "mint", "symbol", "event", "agent", "reason", "price", "pnl_pct"]


def log(mint, symbol, event, agent="", reason="", price="", pnl_pct=""):
    new = not os.path.exists(FILE)
    with open(FILE, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(COLS)
        w.writerow([int(time.time()), mint, symbol, event, agent, reason, price, pnl_pct])


def report():
    if not os.path.exists(FILE):
        print("ledger is empty"); return
    rows = list(csv.DictReader(open(FILE)))
    vetoes = Counter(r["agent"] for r in rows if r["event"] == "VETO")
    exits = [r for r in rows if r["event"] == "EXIT"]
    print("vetoes by agent:", dict(vetoes.most_common()))
    print("court passes:", sum(r["event"] == "PASS" for r in rows),
          "| paper buys:", sum(r["event"] == "BUY" for r in rows))
    for why, n in Counter(r["reason"].split(":")[0] for r in exits).most_common():
        pnl = [float(r["pnl_pct"]) for r in exits if r["reason"].startswith(why)]
        print(f"exit {why:<12} x{n}  avg {sum(pnl) / len(pnl):+.1f}%")


if __name__ == "__main__":
    report()
```

## desk.py

```python
# desk.py -- the loop. scan -> watch -> RUG, SNIPER, LIQUIDITY -> NARRATIVE -> COURT -> paper buy
import time, datetime as dt
from collections import defaultdict
from config import TICKET_USD, MAX_OPEN, SCAN_EVERY_S, GUARD_EVERY_S, MIN_SIGHTINGS
from facts import new_solana_tokens, chain, market
from agents import run_rules
from prompts import Narrative, Ruling, NARRATIVE_PROMPT, COURT_PROMPT
from grok import ask
import guard, ledger

seen = defaultdict(list)     # mint -> market snapshots, oldest first
done = set()                 # judged once, never again
book = {}                    # open paper positions


def judge(mint: str):
    m = market(mint)
    if m is None:
        return
    seen[mint].append(m)
    if len(seen[mint]) < MIN_SIGHTINGS or mint in done:
        return
    done.add(mint)
    c = chain(mint)
    sym = c["symbol"] or mint[:6]
    report = run_rules(c, m, seen[mint])
    vetoes = {k: v for k, v in report.items() if v}
    if vetoes:                                   # one veto kills. no vote, no override
        for agent, why in vetoes.items():
            ledger.log(mint, sym, "VETO", agent, why, m["price"])
        return
    size = TICKET_USD
    since = (dt.date.today() - dt.timedelta(days=3)).isoformat()
    story = ask(NARRATIVE_PROMPT, {"mint": mint, "symbol": sym}, Narrative, x_from=since)
    ruling = ask(COURT_PROMPT, {"chain": c, "market": m, "narrative": story.model_dump()}, Ruling)
    if ruling.verdict != "BUY" or len(book) >= MAX_OPEN:
        ledger.log(mint, sym, "PASS", "court", f"{ruling.likely_death} | {ruling.why}", m["price"])
        return
    book[mint] = {"mint": mint, "symbol": sym, "entry": m["price"], "entry_liq": m["liq"],
                  "peak": m["price"], "opened": time.time(), "half_taken": False, "usd": size}
    ledger.log(mint, sym, "BUY", "court", ruling.likely_death, m["price"])
    print(f"PAPER BUY {sym} ${size:.0f} | watch for: {ruling.likely_death}")


def main():
    last_scan = 0
    while True:
        if time.time() - last_scan > SCAN_EVERY_S:
            last_scan = time.time()
            try:
                fresh = new_solana_tokens()
            except Exception as e:
                print("feed error", e); fresh = []
            for mint in set(fresh) | {k for k in seen if k not in done}:
                try:
                    judge(mint)
                except Exception as e:
                    print("skip", mint[:6], e)
        guard.sweep(book)
        time.sleep(GUARD_EVERY_S)


if __name__ == "__main__":
    main()
```

---

## 10. Run and tune

```
python desk.py      # leave running
python ledger.py    # vetoes by agent, court passes, exits by reason
```

1. mostly stop exits → Court's deaths too vague, tighten the prompt

1. mostly lp_pull / flash_dump → a rule agent is loose, tighten its number

1. zero buys in a week → fine: 175 of 128,090

One change at a time. Write down why.

---

## 11. Cheat sheet

```
1. "how does it kill me?" before "will it pump?"
2. one veto kills
3. code checks facts, grok judges stories, the guard just leaves
4. never the first 20 minutes
5. fast LP growth = someone wants to sell into it
6. court names the death or PASS
7. dated catalyst = PASS
8. 24h time stop
9. paper first, ledger second, money last
```

---

## One more thing the table is hiding

Go back to §7 and look at Friday 20.11, 12:00 UTC.

[image]

All 15 coins fell in the same 4 hours, every one between −4.1% and −6.9%. Different chains of holders, different stories, one move.

It wasn't a one-off. In 15 of the week's 42 candles, all 15 coins moved the same direction. 8 all red, 7 all green.

That's the blind spot of every coin-by-coin filter, including the 6 agents above: they read each coin perfectly and can't see the board. When the whole sector moves as one, a clean contract and an organic narrative don't help you.

The edge in memes isn't finding the winner. It's still having a bankroll when the winner shows up.

📍 Save this so you have the checklist and the code when you need them. 🔁 Send it to whoever in your chat buys first and reads later. 🔔 Follow @x_cha1n 


Personal experiment, not financial advice. DYOR. Most memecoins go to zero; no setup prevents losses.

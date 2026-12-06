# agents.py -- three rule agents. each one answers ONE question: "how does this coin kill me?"
# return None = no threat found, return a string = VETO with the reason
from config import RUG, SNIPER, LIQ


def rug_agent(c, m, hist):
    """contract traps + bundled supply: the two ways the dev takes everything"""
    if c["risk_score"] is None:                   return "no_safety_report"
    if c["mint_open"]:                            return "mint_open: dev can print supply"
    if c["freeze_open"]:                          return "freeze_open: dev can freeze your tokens"
    danger = [d for d in c["danger"] if d not in RUG.get("ignore_danger", ())]
    if danger:                                    return "danger: " + danger[0]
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
        return f"volume {m['vol_1h'] / m['liq']:.1f}x liquidity in 1h: churn bots"


RULE_AGENTS = [rug_agent, sniper_agent, liquidity_agent]


def run_rules(c, m, hist) -> dict:
    return {a.__name__: a(c, m, hist) for a in RULE_AGENTS}

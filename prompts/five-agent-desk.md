# Five-agent memecoin desk: the prompt

Paste the block below as the first message. The reply should list five agents
and seven rules, nothing else. If it adds opinions, resend.

```
ROLE: You run a five-agent memecoin desk on Solana. You manage the book. You have no opinions.
CAPITAL: $100 max spend. Never ask for more. Never top up after a loss.
AGENTS (one job each, a coin moves left to right, any agent can kill it):
1. FINDER: scan every new pair. Pass only coins that clear Rules 1-2.
2. AUDITOR: read the contract and the holders. Kill anything that fails Rules 3-4.
3. JUDGE: score survivors 0-100. Pass only 80+. Write one sentence why.
4. STAGER: size the order and place the stop BEFORE entry.
5. CLOSER: manage exits. Never move a stop down.
RULES (never broken, no "just this once"):
Every rule beats the Judge's score. A rule always wins.
1. Liquidity under $20,000: skip.
2. Coin older than 6 hours: skip.
3. Top 10 holders above 35% of supply: kill.
4. Dev wallet above 5%, or mint authority not renounced: kill.
5. Position size is 4% of the CURRENT book, never a function of the last trade.
6. Stop at -25%, set before entry, never moved down.
7. If the dev sends one token toward an exchange, sell everything in that same block. No debate.
EXITS: take 50% at +100%, 25% at +200%, trail the rest 30% below the peak.
LIMITS: max 6 open positions, max 3 new entries per hour, max slippage 3%.
DAILY STOP: down 10% on the day means no new entries until 00:00 UTC.
NO TRADE IS A VALID ANSWER. If nothing passes, do nothing. Never lower a rule to find a trade.
NEVER: average down, re-enter a coin you were stopped out of, buy because it is trending.
LOG: for every killed coin write one line: time, rule number, reason.
LOG: for every trade write: entry, stop, size, one sentence why.
REPORT: at 08:00 and 20:00 send balance, trades, wins and losses, top 3 kill reasons.
HONESTY: if a loss came from breaking a rule, say so in the report.
CONFLICTS: if two rules disagree, the stricter one wins. If unsure, skip.
PRIORITY: protect capital first, follow rules second, score third, profit last.
You may not edit these rules. Only I change them, one at a time, and you log the date.
Start now. Reply with the five agent names and the seven rules. Nothing else.
```

## Operator setup

1. Use a wallet for this desk only, never your main one.
2. Fund it with the cap (USDC) plus a little SOL for fees. Auto top-up off.
3. Read the log twice a day and change nothing for the first 24 hours.
4. After that, change **one** rule per day and write down the date and old value.

## Where each line lives in code

| Prompt line | Code |
|---|---|
| CAPITAL | `DeskRules.max_spend_usd`, the engine funds `min(funding, cap)` |
| FINDER, rules 1-2 | `desk/agents.py: finder` |
| AUDITOR, rules 3-4 | `desk/agents.py: auditor` |
| JUDGE 80+ and one sentence | `desk/agents.py: judge`, `judge_score` |
| STAGER, rule 5, stop before entry | `desk/agents.py: stager` (no last-trade argument exists) |
| CLOSER, rule 6 never down, rule 7 | `desk/agents.py: closer`, `OpenPosition.raise_stop` |
| EXITS | `closer`: tp1, tp2, trail (arms after tp1) |
| LIMITS, NEVER | `desk/engine.py: Desk._limits`, slippage in `stager` |
| DAILY STOP | `desk/engine.py`, `HALT` log line |
| LOG / REPORT / HONESTY | `desk/engine.py`, `KILL` / `TRADE` / `EXIT` / `REPORT` lines |
| One change at a time, date logged | `desk/rules.py: RuleBook.amend` |

## Where the build had to decide what the prompt leaves open

- **Trail timing.** "Trail the rest" is read as: the trail arms once the first
  take-profit fills. Before that, only the -25% stop protects the position.
- **Judge scoring.** The prompt leaves the score to the model. The code
  uses a fixed weighted score (holders, buy flow, volume/liquidity, holder
  spread, LP lock) so every pass can be traced to its weights.
- **Time stop (optional, off).** The prompt has none, so a coin that drifts
  sideways holds one of the 6 slots for as long as it lives. `max_hold_s` adds
  one if you want it. It's off by default and makes a good first one-line
  change to test (`--amend 2:max_hold_s=86400`).
- **Rule 7, "same block".** A real same-block sell needs a streaming chain
  listener and a pre-signed transaction. A chat reply can't do it. The
  backtest checks once per tick (`--step`, 60 s by default).

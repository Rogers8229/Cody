# Data sources — verified 2026-12-06 from the build sandbox

Rule: a source not in the table below is unused. The Engine's HTTP client (`engine/net.py`) refuses any host that is not
listed in the `allowed-hosts` block at the bottom, plus the host of each Grok Bot webhook URL OPS configures
(must be https). `tests/test_isolation.py` fails the build on any literal URL in code whose host is missing here.

| Name | Endpoint used | Key | Rate limit | Cost | Verified 2026-12-06 |
|---|---|---|---|---|---|
| Alpaca Market Data — crypto bars | `GET https://data.alpaca.markets/v1beta3/crypto/us/bars?symbols=&timeframe=&start=&end=&limit=&page_token=` | none needed for crypto (ran without key) | 200 calls/min (Basic plan table on docs "About Market Data API") — shared with your trend bot's login when keyed; Engine self-limits to 30/min | free | 200 OK, 2y hourly bars pulled |
| Alpaca Market Data — latest quotes | `GET https://data.alpaca.markets/v1beta3/crypto/us/latest/quotes?symbols=` | none | same | free | 200 OK: DOGE, SHIB, PEPE, TRUMP, BONK, WIF quoted; FLOKI, POPCAT empty |
| Alpaca Market Data — latest order books | `GET https://data.alpaca.markets/v1beta3/crypto/us/latest/orderbooks?symbols=` | none | same | free | 200 OK, bids/asks with p,s |
| Alpaca Trading API (paper) | `https://paper-api.alpaca.markets/v2/assets?asset_class=crypto`, `/v2/orders` (POST, GET by client_order_id via `/v2/orders:by_client_order_id`, DELETE `/v2/orders/{id}`), `/v2/positions/{symbol}`, `/v2/account` | APCA-API-KEY-ID + APCA-API-SECRET-KEY (new paper account) | not sure — check docs.alpaca.markets "Rate Limits" | free (paper) | **UNTESTED**: host blocked by this sandbox's proxy (HTTP 403). OPS confirms with `desk doctor` |
| Alpaca crypto fees | docs.alpaca.markets/us/docs/crypto-fees | — | — | Tier 1 (0–100k 30d volume): maker 0.15%, taker 0.25% | read 2026-12-06; paper fee charging: not sure → ledger always applies these |
| RugCheck — token report summary | `GET https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary` (fields: tokenProgram, tokenType, risks[], score, score_normalised, lpLockedPct) | none for these GETs | not stated in swagger (429 "Rate limit exceeded" exists); Engine self-limits to 20/min | free | 200 OK |
| RugCheck — full report | `GET https://api.rugcheck.xyz/v1/tokens/{mint}/report` | none | as above | free | in swagger `doc.json`; fields used defensively (missing → gate FAILS) |
| RugCheck — new tokens | `GET https://api.rugcheck.xyz/v1/stats/new_tokens` (mint, symbol, creator, mintAuthority, freezeAuthority, program, createAt) | none | as above | free | 200 OK — **chosen launch feed** |
| Jupiter — swap quote | `GET https://lite-api.jup.ag/swap/v1/quote?inputMint=&outputMint=&amount=&slippageBps=` (outAmount, priceImpactPct, routePlan) | none on lite-api; `api.jup.ag` takes `x-api-key` (free key at developers.jup.ag) | not sure — check dev.jup.ag "API rate limit" | free | lite-api 200 OK; api.jup.ag 200 OK without key |
| GeckoTerminal — new pools | `GET https://api.geckoterminal.com/api/v2/networks/solana/new_pools` | none | not sure (got one 429 on first call) — Engine self-limits to 10/min | free | 200 OK on retry |
| GeckoTerminal — pool OHLCV | `GET https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate=1` | none | as above | free | path from GeckoTerminal API guide; not called in sandbox — UNTESTED |
| DexScreener — pairs for token | `GET https://api.dexscreener.com/tokens/v1/solana/{mint}` | none | docs: 300 req/min for pairs endpoints, 60/min for profiles/boosts | free | 200 OK |
| DexScreener — paid orders | `GET https://api.dexscreener.com/orders/v1/solana/{mint}` | none | 60/min | free | path from docs reference; **red-flag input only, never discovery** — UNTESTED |
| Solana RPC (public) | `POST https://api.mainnet-beta.solana.com` (getAccountInfo jsonParsed, getTokenLargestAccounts) | none | public, low; use Helius when keyed | free | getHealth → ok |
| Helius RPC | `POST https://mainnet.helius-rpc.com/?api-key=` | HELIUS_API_KEY | free plan limits: check helius.dev/pricing | free tier | 401 without key (expected) — UNTESTED with key |
| Telegram Bot API | `POST https://api.telegram.org/bot<TOKEN>/sendMessage`, `getUpdates` | TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID | not sure | free | **UNTESTED**: blocked by sandbox proxy |
| Anthropic Messages API (COUNSEL, optional) | `POST https://api.anthropic.com/v1/messages` | ANTHROPIC_API_KEY | per account | paid — off unless you add the key | host reachable (404 on bare GET, expected) |
| Fed FOMC calendar | https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm | — | — | free | 200 OK — read by CATALYST, entered with `desk intel add catalyst`; Engine does not scrape |
| BLS release schedule (CPI, NFP) | https://www.bls.gov/schedule/news_release/cpi.htm , empsit.htm | — | — | free | 403 to scripts from sandbox — CATALYST reads it in its browser |
| Solscan | `https://solscan.io/token/{mint}`, `/tx/{sig}` | — | — | links only, never requested | — |
| xAI API x_search (PULSE fallback only) | api.x.ai | XAI_API_KEY | — | paid — off unless you add the key | blocked by sandbox; the Engine never calls it |

## Venue research (owner-approved cost test, 2026-12-06): research only, NOT used by the live Engine

| Name | Endpoint / page | Key | Rate limit | Cost (lowest tier) | Verified 2026-12-06 |
|---|---|---|---|---|---|
| Kraken Pro fee schedule | https://www.kraken.com/pro/fees | — | — | Tier 1 ($0+ 30-day spot volume): **maker 0.40%, taker 0.80%** (Tier 2 $2.5K+: 0.30%/0.60%; Tier 3 $10K+: 0.22%/0.38%) | read from the page as served to this sandbox; full ladder down to Tier 12 ($10M+): 0.00%/0.10%; confirm on the page from your own account |
| Kraken asset pairs | `GET https://api.kraken.com/0/public/AssetPairs?pair=XDGUSD,SHIBUSD,PEPEUSD,TRUMPUSD,BONKUSD,WIFUSD` | none | not sure: docs.kraken.com | free | all six listed and online; the API's fee arrays are empty (fees only on the page) |
| Kraken order book | `GET https://api.kraken.com/0/public/Depth?pair=<pair>&count=100` | none | not sure: docs.kraken.com | free | 200 OK; $100 walk-the-book half-costs: DOGE 0.027%, SHIB 0.097%, PEPE 0.062%, TRUMP 0.186%, BONK 0.097%, WIF 0.207% |
| Coinbase Advanced fee schedule | https://help.coinbase.com/en/coinbase/trading-and-funding/advanced-trade/advanced-trade-fees | — | — | **NOT VERIFIED**: the page refuses scripts (HTTP 403) | not used; QUANT can run the cost test on Grok Bot with `desk backtest --fee-entry --fee-exit --spreads` once a fee is read from the page |
| Coinbase Exchange public API | `GET https://api.exchange.coinbase.com/products/<ID>` (candles/book) | none | not sure: docs.cdp.coinbase.com | free | reachable (200) after the owner allowed the host; not used |

Not used: pump.fun frontend API (blocked here, undocumented), DexScreener boosts as discovery (paid placement).

```allowed-hosts
data.alpaca.markets
paper-api.alpaca.markets
api.rugcheck.xyz
lite-api.jup.ag
api.jup.ag
api.geckoterminal.com
api.dexscreener.com
api.mainnet-beta.solana.com
mainnet.helius-rpc.com
api.telegram.org
api.anthropic.com
```

Links shown in case files and receipts only (the Engine never sends a request to these):

```link-only-hosts
solscan.io
dexscreener.com
www.geckoterminal.com
x.com
```

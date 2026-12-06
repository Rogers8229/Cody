# config.py -- every threshold lives here. change numbers here, nowhere else
# AGGRESSIVE settings: looser than the article. Its original numbers are in the "article:" comments.
# Not loosened, on purpose: mint/freeze authority must be revoked, Rugcheck danger flags still veto
# (except the two that only repeat our own checks), the LP must be locked, and the guard still
# leaves the moment liquidity is pulled.
MODEL = "grok-4.7"            # check console.x.ai for the current name
TICKET_USD = 20               # flat paper ticket, never sized by conviction
MAX_OPEN = 5                  # open positions at once                              (article: 3)
SCAN_EVERY_S = 60             # desk loop
GUARD_EVERY_S = 15            # exit guard loop, faster on purpose
MIN_SIGHTINGS = 2             # scans a coin must be seen in before it can be judged (article: 3)
DAILY_LOSS_LIMIT_USD = 20     # realized paper losses in one UTC day; hit it and nothing new is judged
                              # until 00:00 UTC (20% of a 5 x $20 book). the guard keeps managing exits
FEED = {"geckoterminal": ("new_pools", "trending_pools"),  # free, no key. DexScreener profiles always on
        "gecko_every_s": 120,         # GeckoTerminal's free API rate-limits; its new-pools page lasts ~2 min
        "min_reserve_usd": 5_000}     # skip pools far under LIQ min_usd: pump.fun curves start at $1-4k

RUG    = {"max_risk_score": 60,          # Rugcheck normalised risk score       (article: 40)
          "min_lp_locked_pct": 90,       # LP locked or burned                  (article: 95)
          "max_insider_nets": 1,         # linked wallet networks (bundles)     (article: 0)
          "max_top10_pct": 40,           # top 10 holders, pool excluded        (article: 30)
          "max_creator_pct": 5,          # dev wallet                           (article: 3)
          # Rugcheck danger flags that only repeat our own liquidity / top-10 checks, so our
          # numbers above decide. Every other danger flag still vetoes.        (article: none)
          "ignore_danger": ("Low Liquidity", "Top 10 holders high ownership")}
SNIPER = {"min_age_min": 10,             # skip the sniper window               (article: 20)
          "max_age_min": 7 * 24 * 60,    # oldest coin this desk trades         (article: 72 h)
          "max_insider_hold_pct": 15}    # flagged early wallets still holding  (article: 10)
LIQ    = {"min_usd": 10_000,             # pool size                            (article: 40_000)
          "min_lp_to_fdv": 0.05,         # pool vs fully diluted value          (article: 0.08)
          "max_jump_pct": 35,            # pool growth since first seen         (article: 20)
          "min_trades_1h": 60,           # buys + sells in the last hour        (article: 150)
          "max_vol_to_liq_1h": 6.0}      # 1h volume vs pool (churn bots)       (article: 3.0)
EXIT   = {"stop_pct": -25,               # hard stop                            (article: -18)
          "flash_5m_pct": -18,           # dump in 5 minutes                    (article: -12)
          "lp_drop_pct": 15,             # liquidity pulled: unchanged, this is how rugs start
          "take_half_pct": 100,          # book half here, let the rest ride    (article: 60)
          "trail_pct": 30,               # trailing stop after the half         (article: 25)
          "max_hold_h": 24}              # time stop: unchanged

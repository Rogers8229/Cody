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

"""The six repositories, one job each, and a probe that says what each needs.

A probe never installs anything and never calls a network. It only looks at
what is already on this machine (importable modules, CLIs on PATH, local
clones, environment variable *names*) and reports what is missing.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

# Stage names, in workflow order.
DEBATE = "debate"
SECOND_OPINION = "second_opinion"
CONNECT = "connect"
BACKTEST = "backtest"
REPLAY = "replay"
EXECUTION = "execution"

LLM_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY",
            "GROQ_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY")
TRADINGAGENTS_KEYS = ("TAURIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                      "GEMINI_API_KEY", "GOOGLE_API_KEY", "DEEPSEEK_API_KEY",
                      "OPENROUTER_API_KEY", "TRADINGAGENTS_MODEL_API_KEY")


@dataclass(frozen=True)
class Repo:
    key: str
    name: str
    url: str
    stars: str
    stage: str
    role: str
    install: str
    python_module: str | None = None
    cli: str | None = None
    clone_env: str | None = None          # env var naming a local clone
    clone_marker: str | None = None       # file that must exist in the clone
    env_one_of: tuple[tuple[str, ...], ...] = ()   # each group: one key needed
    key_file: str | None = None           # a stored-keys file that also satisfies it
    wired: bool = False                   # does this desk call the repo itself?
    notes: str = ""


REPOS: tuple[Repo, ...] = (
    Repo(
        key="tradingagents", name="TradingAgents",
        url="https://github.com/TauricResearch/TradingAgents", stars="125K",
        stage=DEBATE,
        role="Analysts debate the trade: bull conditions, bear failure points, "
             "shared assumptions, strongest objection.",
        install="npm i -g @tauric/tradingagents  (Node 22+)",
        cli="tradingagents",
        env_one_of=(TRADINGAGENTS_KEYS,),
        key_file="~/.tauric/tradingagents/credentials.json",
        wired=True,
        notes="v1+ is a TypeScript CLI; the desk asks one question with "
              "`tradingagents -p ... --json`. A model key is required; with a "
              "non-Tauric model, filings/news data need a Tauric key too.",
    ),
    Repo(
        key="ai_hedge_fund", name="ai-hedge-fund",
        url="https://github.com/virattt/ai-hedge-fund", stars="65K",
        stage=SECOND_OPINION,
        role="Independent AI investors review the same idea in their own "
             "style; disagreements are kept.",
        install="python3 -m venv .venv-aihf && .venv-aihf/bin/pip install aihf "
                "(own venv: it pins numpy<2, freqtrade needs numpy 2)",
        cli=".venv-aihf/bin/python",
        env_one_of=(("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
                     "GOOGLE_API_KEY", "XAI_API_KEY", "MOONSHOT_API_KEY"),
                    ("FINANCIAL_DATASETS_API_KEY", "X402_WALLET_PRIVATE_KEY")),
        wired=True,
        notes="v2 (`aihf`): the desk calls each investor agent's predict() "
              "through tools/aihf_views.py. Its default model is Anthropic's. "
              "Fundamentals-driven, so it mostly abstains on crypto tickers.",
    ),
    Repo(
        key="freqtrade", name="freqtrade",
        url="https://github.com/freqtrade/freqtrade", stars="58K",
        stage=BACKTEST,
        role="Backtest the strategy on historical data; record dates, market "
             "and settings; keep test and live results apart.",
        install="pip install freqtrade (or the official Docker image); then "
                "freqtrade create-userdir and download-data",
        cli="freqtrade",
        wired=True,
        notes="Needs a strategy file, a config.json and downloaded candles. "
              "No API keys are needed to backtest.",
    ),
    Repo(
        key="ccxt", name="ccxt",
        url="https://github.com/ccxt/ccxt", stars="45K",
        stage=CONNECT,
        role="One API to 100+ crypto exchanges: match symbol and exchange, "
             "fetch market info, stamp exchange name and time.",
        install="pip install ccxt",
        python_module="ccxt",
        wired=True,
        notes="Public market data needs no key. Private endpoints need the "
              "operator's exchange key, which this desk never asks for.",
    ),
    Repo(
        key="nautilus_trader", name="nautilus_trader",
        url="https://github.com/nautechsystems/nautilus_trader", stars="32K",
        stage=REPLAY,
        role="Replay market events in order and compare behaviour with the "
             "backtest; flag material differences.",
        install="pip install nautilus_trader",
        python_module="nautilus_trader",
        wired=False,
        notes="The desk's replay is an event-ordered stand-in until a "
              "BacktestEngine script is written for the chosen venue/instrument.",
    ),
    Repo(
        key="hummingbot", name="hummingbot",
        url="https://github.com/hummingbot/hummingbot", stars="21K",
        stage=EXECUTION,
        role="Execution and market making, only for strategies the operator "
             "approved; orders, fills and status go to the desk log.",
        install="Docker: git clone https://github.com/hummingbot/hummingbot && "
                "docker compose up -d; then set HUMMINGBOT_DIR",
        cli="hummingbot", clone_env="HUMMINGBOT_DIR",
        clone_marker="docker-compose.yml",
        wired=False,
        notes="Exchange keys live inside hummingbot (encrypted), never in this "
              "desk. Execution here is paper until the operator wires it.",
    ),
)

REPO_BY_STAGE = {r.stage: r for r in REPOS}


@dataclass
class SetupStatus:
    repo: Repo
    installed: bool
    found_at: str = ""
    missing: list[str] = field(default_factory=list)

    @property
    def can_run(self) -> bool:
        """The desk can call the real repo right now."""
        return self.repo.wired and self.installed and not self.missing

    @property
    def label(self) -> str:
        if self.can_run:
            return "ready"
        if not self.repo.wired and self.installed and not self.missing:
            return "installed, adapter not wired (stand-in used)"
        return "stand-in (setup missing)"

    def to_dict(self) -> dict:
        return {"repo": self.repo.name, "url": self.repo.url,
                "stage": self.repo.stage, "role": self.repo.role,
                "installed": self.installed, "found_at": self.found_at,
                "wired": self.repo.wired, "can_run": self.can_run,
                "status": self.label, "missing": list(self.missing)}


def _module_found(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def probe(repo: Repo, env: Mapping[str, str] | None = None,
          extra_missing: list[str] | None = None,
          cli: str | None = None) -> SetupStatus:
    env = os.environ if env is None else env
    found = ""
    cli = cli or repo.cli
    if repo.python_module and _module_found(repo.python_module):
        found = f"python module '{repo.python_module}'"
    elif cli and shutil.which(cli):
        found = f"cli '{shutil.which(cli)}'"
    elif repo.clone_env and env.get(repo.clone_env):
        clone = Path(env[repo.clone_env])
        if repo.clone_marker is None or (clone / repo.clone_marker).exists():
            found = f"clone at {clone}"
    st = SetupStatus(repo=repo, installed=bool(found), found_at=found)
    if not found:
        st.missing.append(f"install: {repo.install}")
    stored = bool(repo.key_file) and Path(repo.key_file).expanduser().exists()
    for group in repo.env_one_of:
        if not stored and not any(env.get(k) for k in group):
            st.missing.append("set one of: " + " / ".join(group))
    st.missing.extend(extra_missing or [])
    return st


def probe_all(env: Mapping[str, str] | None = None,
              extra: Mapping[str, list[str]] | None = None,
              cli: Mapping[str, str] | None = None) -> list[SetupStatus]:
    extra, cli = extra or {}, cli or {}
    return [probe(r, env, list(extra.get(r.key, [])), cli.get(r.key))
            for r in REPOS]

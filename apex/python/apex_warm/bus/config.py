"""``[bus]`` configuration and connection (mirror of ``apex_bus::config``)."""

from __future__ import annotations

import logging
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .bus import Bus
from .codec import JSON, MSGPACK
from .memory import MemoryTransport
from .topology import DEFAULT_TOPOLOGY_PATH, Topology

log = logging.getLogger(__name__)
_VAR = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}")


def expand_env(text: str) -> str:
    """``${NAME}`` / ``${NAME:-default}``; unset without default is an error."""
    def sub(m: re.Match) -> str:
        name, default = m.group(1), m.group(2)
        value = os.environ.get(name)
        if value is None:
            if default is None:
                raise KeyError(f"environment variable {name} is not set")
            return default
        return value
    return "\n".join(line if line.lstrip().startswith("#") else _VAR.sub(sub, line) for line in text.splitlines())


@dataclass
class BusConfig:
    backend: str = "nats"
    nats_url: str = "nats://127.0.0.1:4222"
    redis_url: str | None = None
    fallback_to_redis: bool = False
    codec: str = "msgpack"
    topology_file: str | None = None
    redis_prefix: str = "apex"
    namespace: str | None = None
    client_name: str = "apex-warm"

    @classmethod
    def from_toml(cls, path: str | Path) -> "BusConfig":
        raw = tomllib.loads(expand_env(Path(path).read_text()))
        return cls(**raw.get("bus", {}))

    def topology(self) -> Topology:
        t = Topology.load(self.topology_file or DEFAULT_TOPOLOGY_PATH)
        return t.namespaced(self.namespace) if self.namespace else t


async def connect(cfg: BusConfig) -> Bus:
    topology = cfg.topology()

    async def redis():
        from .redis_bus import RedisTransport
        if not cfg.redis_url:
            raise ValueError("redis_url is not set")
        return await RedisTransport.connect(cfg.redis_url, cfg.redis_prefix)

    if cfg.backend == "memory":
        transport = MemoryTransport()
    elif cfg.backend == "redis":
        transport = await redis()
    elif cfg.backend == "nats":
        from .nats_bus import NatsTransport
        try:
            transport = await NatsTransport.connect(cfg.nats_url, cfg.client_name)
        except Exception as exc:  # noqa: BLE001
            if not (cfg.fallback_to_redis and cfg.redis_url):
                raise
            log.error("NATS unreachable at startup (%s): falling back to Redis Streams", exc)
            transport = await redis()
    else:
        raise ValueError(f"unknown backend {cfg.backend!r}")
    bus = Bus(transport, topology, content_type=JSON if cfg.codec == "json" else MSGPACK, namespace=cfg.namespace)
    await bus.ensure_topology()
    return bus

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "bus"
CONFIGS = Path(__file__).resolve().parents[2] / "configs"
NATS_URL = os.environ.get("APEX_TEST_NATS_URL")
REDIS_URL = os.environ.get("APEX_TEST_REDIS_URL")

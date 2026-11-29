"""
Settings from .env,
and the match mapping from matches.json.
"""

import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # real environment variables win over .env

PROVIDER_A = "provider-a"
PROVIDER_B = "provider-b"

DATABASE_URL = os.environ["DATABASE_URL"]
PRIMARY_PROVIDER = os.environ["PRIMARY_PROVIDER"]
if PRIMARY_PROVIDER not in (PROVIDER_A, PROVIDER_B):
    raise ValueError(f"PRIMARY_PROVIDER must be {PROVIDER_A} or {PROVIDER_B}, got {PRIMARY_PROVIDER!r}")
PROVIDER_B_URL = os.environ["PROVIDER_B_URL"]  # empty disables polling
POLL_INTERVAL_SECONDS = float(os.environ["POLL_INTERVAL_SECONDS"])

MATCHES = json.loads((Path(__file__).parent / "matches.json").read_text())["matches"]

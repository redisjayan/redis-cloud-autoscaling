"""
Configuration for the Redis Cloud memory autoscaler.

Every value can be overridden with an environment variable of the same name —
values set here are the defaults. Keep secrets out of version control:
prefer env vars (or a secrets manager) for the two API keys in real use.
"""

import os


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


# --------------------------------------------------------------------------- #
# Redis Cloud REST API credentials (console -> Access Management -> API Keys)
# Same key pair the rediscloud Terraform provider uses.
# --------------------------------------------------------------------------- #
REDIS_CLOUD_API_KEY = os.getenv("REDIS_CLOUD_API_KEY", "")        # x-api-key (account key)
REDIS_CLOUD_SECRET_KEY = os.getenv("REDIS_CLOUD_SECRET_KEY", "")  # x-api-secret-key (user secret)
API_BASE = os.getenv("API_BASE", "https://api.redislabs.com/v1")

# --------------------------------------------------------------------------- #
# Target database
# --------------------------------------------------------------------------- #
SUBSCRIPTION_ID = _i("SUBSCRIPTION_ID", 0)   # e.g. 123456
DATABASE_ID = _i("DATABASE_ID", 0)           # e.g. 987654

# Optional: database connection string for a live PING health check before
# scaling, e.g. "rediss://default:<password>@<private-endpoint>:14000".
# Leave empty to skip the connectivity check (API status is always checked).
REDIS_URL = os.getenv("REDIS_URL", "")

# --------------------------------------------------------------------------- #
# Scaling policy
# --------------------------------------------------------------------------- #
SCALE_UP_THRESHOLD = _f("SCALE_UP_THRESHOLD", 0.70)     # scale up at >= 70% used
SCALE_DOWN_THRESHOLD = _f("SCALE_DOWN_THRESHOLD", 0.30) # scale down at <= 30% used
SCALE_UP_FACTOR = _f("SCALE_UP_FACTOR", 1.5)            # grow to 150% (+50%)
SCALE_DOWN_FACTOR = _f("SCALE_DOWN_FACTOR", 0.7)        # shrink to 70% (-30%)

COOLDOWN_SECONDS = _i("COOLDOWN_SECONDS", 3600)         # 1 hour between actions
POLL_INTERVAL_SECONDS = _i("POLL_INTERVAL_SECONDS", 60) # utilization check cadence
TASK_TIMEOUT_SECONDS = _i("TASK_TIMEOUT_SECONDS", 1800) # max wait for a resize task

MIN_DATASET_GB = _f("MIN_DATASET_GB", 1.0)              # never shrink below
MAX_DATASET_GB = _f("MAX_DATASET_GB", 500.0)            # never grow above

# Scale-down safety margin: skip shrinking if stored data would exceed this
# fraction of the target size (Redis Cloud rejects sizes below stored data).
SCALE_DOWN_FIT_RATIO = _f("SCALE_DOWN_FIT_RATIO", 0.9)

DRY_RUN = os.getenv("DRY_RUN", "").lower() in ("1", "true", "yes")

#!/usr/bin/env python3
"""
Redis Cloud memory autoscaler.

Monitors a Redis Cloud Pro database's memory utilization via the Redis Cloud
REST API and resizes its dataset size:

  - utilization >= SCALE_UP_THRESHOLD   (default 70%) -> scale UP to 150% (x1.5)
  - utilization <= SCALE_DOWN_THRESHOLD (default 30%) -> scale DOWN to 70% (x0.7)
  - after any scaling action, a cooldown (default 1 hour) suppresses further
    scaling activity

All tunables live in config.py (each overridable by env var of the same name).

Before ANY scaling activity the database state is validated:
  1. API status must be "active" (not pending changes, backups, imports, ...)
  2. sizing + usage fields must be present and sane
  3. optional live PING over REDIS_URL (skipped if unset)

Endpoints used (async API):
  GET  /subscriptions/{sub}/databases/{db}   read size, used memory, status
  PUT  /subscriptions/{sub}/databases/{db}   apply new datasetSizeInGb
  GET  /tasks/{taskId}                       poll until resize completes

Usage:
  pip install requests redis
  # fill in config.py (or export the env vars), then:
  python3 memory_autoscaler.py

IMPORTANT: if Terraform manages this database, add
  lifecycle { ignore_changes = [dataset_size_in_gb] }
to the rediscloud_subscription_database resource, otherwise the next
`terraform apply` will revert whatever this script scales.
"""

from __future__ import annotations

import logging
import sys
import time

import requests

import config as cfg

log = logging.getLogger("rc-autoscaler")


# --------------------------------------------------------------------------- #
# Redis Cloud REST API client
# --------------------------------------------------------------------------- #
class RedisCloudClient:
    def __init__(self, api_key: str, secret_key: str, timeout: int = 30):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "x-api-key": api_key,
                "x-api-secret-key": secret_key,
                "Content-Type": "application/json",
            }
        )
        self.timeout = timeout

    def _get(self, path: str) -> dict:
        r = self.session.get(f"{cfg.API_BASE}{path}", timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def get_database(self) -> dict:
        return self._get(
            f"/subscriptions/{cfg.SUBSCRIPTION_ID}/databases/{cfg.DATABASE_ID}"
        )

    def update_dataset_size(self, new_size_gb: float) -> str:
        """Issue the resize. Returns the async taskId."""
        r = self.session.put(
            f"{cfg.API_BASE}/subscriptions/{cfg.SUBSCRIPTION_ID}"
            f"/databases/{cfg.DATABASE_ID}",
            json={"datasetSizeInGb": new_size_gb},
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json()["taskId"]

    def wait_for_task(self, task_id: str) -> bool:
        """Poll GET /tasks/{id} until completion. True on success."""
        deadline = time.time() + cfg.TASK_TIMEOUT_SECONDS
        while time.time() < deadline:
            task = self._get(f"/tasks/{task_id}")
            status = task.get("status", "")
            if status == "processing-completed":
                return True
            if status == "processing-error":
                log.error("Task %s failed: %s", task_id, task.get("response"))
                return False
            log.debug("Task %s status: %s", task_id, status)
            time.sleep(15)
        log.error("Task %s timed out after %ss", task_id, cfg.TASK_TIMEOUT_SECONDS)
        return False


# --------------------------------------------------------------------------- #
# Database state validation — run before ANY scaling decision
# --------------------------------------------------------------------------- #
def validate_database_state(db: dict) -> tuple[bool, str]:
    """Return (ok, reason). Scaling proceeds only when ok is True."""
    # 1. Control-plane status: only a stable, active database may be resized.
    status = db.get("status", "unknown")
    if status != "active":
        return False, f"database status is '{status}' (needs 'active')"

    # 2. Required sizing/usage fields present and sane.
    size = db.get("datasetSizeInGb") or db.get("memoryLimitInGb")
    if not size or float(size) <= 0:
        return False, "missing/invalid datasetSizeInGb in API response"
    used_mb = db.get("memoryUsedInMb")
    if used_mb is None or float(used_mb) < 0:
        return False, "missing memoryUsedInMb in API response"

    # 3. Optional data-plane health check: PING the database itself.
    if cfg.REDIS_URL:
        try:
            import redis  # lazy import; only needed when REDIS_URL is set

            conn = redis.from_url(
                cfg.REDIS_URL, socket_timeout=5, socket_connect_timeout=5
            )
            if not conn.ping():
                return False, "database did not answer PING"
        except ImportError:
            log.warning("redis-py not installed — skipping PING check "
                        "(pip install redis)")
        except Exception as e:  # connection/auth failures
            return False, f"PING failed: {e}"

    return True, "ok"


# --------------------------------------------------------------------------- #
# Autoscaler
# --------------------------------------------------------------------------- #
class MemoryAutoscaler:
    def __init__(self, client: RedisCloudClient):
        self.client = client
        self.last_scale_ts: float = 0.0  # epoch of last scaling action

    def _in_cooldown(self) -> bool:
        remaining = cfg.COOLDOWN_SECONDS - (time.time() - self.last_scale_ts)
        if self.last_scale_ts and remaining > 0:
            log.info("In cooldown — %dm %ds remaining",
                     remaining // 60, remaining % 60)
            return True
        return False

    @staticmethod
    def _clamp(size_gb: float) -> float:
        return round(max(cfg.MIN_DATASET_GB, min(cfg.MAX_DATASET_GB, size_gb)), 1)

    def evaluate_once(self) -> None:
        db = self.client.get_database()

        ok, reason = validate_database_state(db)
        if not ok:
            log.warning("State validation failed — no scaling: %s", reason)
            return

        current_gb = float(db.get("datasetSizeInGb") or db["memoryLimitInGb"])
        used_gb = float(db["memoryUsedInMb"]) / 1024.0
        utilization = used_gb / current_gb
        log.info("size=%.1f GB  used=%.2f GB  utilization=%.1f%%",
                 current_gb, used_gb, utilization * 100)

        if utilization >= cfg.SCALE_UP_THRESHOLD:
            target = self._clamp(current_gb * cfg.SCALE_UP_FACTOR)
            if target <= current_gb:
                log.warning("Scale-up needed but already at ceiling (%.1f GB)",
                            current_gb)
                return
            self._scale(current_gb, target, "UP", utilization)

        elif utilization <= cfg.SCALE_DOWN_THRESHOLD:
            target = self._clamp(current_gb * cfg.SCALE_DOWN_FACTOR)
            if target >= current_gb:
                log.info("Scale-down suggested but already at floor (%.1f GB)",
                         current_gb)
                return
            # Safety: Redis Cloud rejects sizes smaller than stored data.
            if used_gb > target * cfg.SCALE_DOWN_FIT_RATIO:
                log.warning(
                    "Skipping scale-down: %.2f GB used would exceed %.0f%% of "
                    "target %.1f GB",
                    used_gb, cfg.SCALE_DOWN_FIT_RATIO * 100, target,
                )
                return
            self._scale(current_gb, target, "DOWN", utilization)

    def _scale(self, current: float, target: float,
               direction: str, util: float) -> None:
        log.info("Scaling %s: %.1f GB -> %.1f GB (utilization %.1f%%)",
                 direction, current, target, util * 100)
        if cfg.DRY_RUN:
            log.info("[dry-run] would PUT datasetSizeInGb=%.1f", target)
            self.last_scale_ts = time.time()
            return

        task_id = self.client.update_dataset_size(target)
        log.info("Resize task submitted: %s — waiting for completion", task_id)
        ok = self.client.wait_for_task(task_id)
        log.info("Resize %s", "completed — cooldown started" if ok else "FAILED")
        # Start cooldown either way so a failing resize isn't retried in a loop.
        self.last_scale_ts = time.time()

    def run(self) -> None:
        log.info(
            "Monitoring db %s/%s — up at >=%.0f%% (x%.2f), down at <=%.0f%% "
            "(x%.2f), cooldown %dm, poll %ds%s",
            cfg.SUBSCRIPTION_ID, cfg.DATABASE_ID,
            cfg.SCALE_UP_THRESHOLD * 100, cfg.SCALE_UP_FACTOR,
            cfg.SCALE_DOWN_THRESHOLD * 100, cfg.SCALE_DOWN_FACTOR,
            cfg.COOLDOWN_SECONDS // 60, cfg.POLL_INTERVAL_SECONDS,
            "  [DRY RUN]" if cfg.DRY_RUN else "",
        )
        while True:
            try:
                if not self._in_cooldown():
                    self.evaluate_once()
            except requests.HTTPError as e:
                body = e.response.text[:300] if e.response is not None else ""
                log.error("API error: %s — %s", e, body)
            except Exception as e:  # noqa: BLE001 — keep the monitor alive
                log.error("Unexpected error: %s", e)
            time.sleep(cfg.POLL_INTERVAL_SECONDS)


# --------------------------------------------------------------------------- #
def _validate_config() -> None:
    problems = []
    if not cfg.REDIS_CLOUD_API_KEY or not cfg.REDIS_CLOUD_SECRET_KEY:
        problems.append("REDIS_CLOUD_API_KEY / REDIS_CLOUD_SECRET_KEY not set")
    if not cfg.SUBSCRIPTION_ID or not cfg.DATABASE_ID:
        problems.append("SUBSCRIPTION_ID / DATABASE_ID not set")
    if not (0 < cfg.SCALE_DOWN_THRESHOLD < cfg.SCALE_UP_THRESHOLD < 1):
        problems.append("need 0 < SCALE_DOWN_THRESHOLD < SCALE_UP_THRESHOLD < 1")
    if cfg.SCALE_UP_FACTOR <= 1 or not (0 < cfg.SCALE_DOWN_FACTOR < 1):
        problems.append("need SCALE_UP_FACTOR > 1 and 0 < SCALE_DOWN_FACTOR < 1")
    if problems:
        sys.exit("Config errors:\n  - " + "\n  - ".join(problems))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    _validate_config()
    client = RedisCloudClient(cfg.REDIS_CLOUD_API_KEY, cfg.REDIS_CLOUD_SECRET_KEY)
    try:
        MemoryAutoscaler(client).run()
    except KeyboardInterrupt:
        log.info("Stopped.")


if __name__ == "__main__":
    main()

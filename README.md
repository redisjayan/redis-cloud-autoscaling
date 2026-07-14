# Redis Cloud Memory Autoscaler

A lightweight Python service that monitors the memory utilization of a Redis Cloud **Pro** database and automatically resizes it through the [Redis Cloud REST API](https://redis.io/docs/latest/operate/rc/api/) — scaling up under memory pressure and scaling back down when the database is over-provisioned. Redis Cloud applies every resize **online**, with no downtime.

## Scaling policy (defaults)

| Condition | Action |
|---|---|
| Memory utilization ≥ **70%** | Scale **up** to 150% of current size (+50%) |
| Memory utilization ≤ **30%** | Scale **down** to 70% of current size (−30%) |
| After any scaling action | **1 hour cooldown** — no further scaling |
| Between 30% and 70% | No action (hysteresis band prevents thrash) |

All values are configurable — see [Configuration](#configuration).

## Architecture

![Architecture block diagram](architecture.png)

<details>
<summary>Diagram source (Mermaid)</summary>

```mermaid
flowchart TB
    subgraph ENV["Your environment"]
        CFG["config.py<br/>thresholds, factors, cooldown,<br/>credentials, min/max limits"]
        subgraph AS["memory_autoscaler.py"]
            LOOP["Monitor loop<br/>(every POLL_INTERVAL_SECONDS)"]
            VAL["State validation<br/>1. status == active<br/>2. sizing fields sane<br/>3. optional PING"]
            DEC{"utilization =<br/>used / dataset size"}
            SCALE["Resize request<br/>new size = current x factor<br/>(clamped to min/max)"]
            COOL["Cooldown timer<br/>(COOLDOWN_SECONDS)"]
        end
    end

    subgraph RC["Redis Cloud (managed)"]
        API["REST API<br/>api.redislabs.com/v1"]
        TASK["Async resize task"]
        DB[("Pro database<br/>datasetSizeInGb")]
    end

    CFG --> LOOP
    LOOP -- "1 GET subscription database" --> API
    API -- "2 size, memoryUsedInMb, status" --> VAL
    VAL -- "valid" --> DEC
    DEC -- "&ge; 70% : scale up x1.5" --> SCALE
    DEC -- "&le; 30% : scale down x0.7<br/>(fit guard: data &le; 90% of target)" --> SCALE
    DEC -- "30–70% : no action" --> LOOP
    SCALE -- "3 PUT datasetSizeInGb" --> API
    API --> TASK
    TASK -- "4 poll task status" --> LOOP
    TASK -- "online resize / reshard" --> DB
    SCALE --> COOL
    COOL -- "blocks scaling for 1h" --> LOOP
    DB -. "optional PING via REDIS_URL" .-> VAL
```

</details>

**Flow:** the monitor loop reads the database via the REST API → validates the database state → computes utilization → if a threshold is crossed, submits a resize (`PUT`) → Redis Cloud performs the resize online as an async task, which the script polls to completion → the cooldown timer then suppresses all scaling for one hour.

## Files

| File | Purpose |
|---|---|
| `memory_autoscaler.py` | Monitor loop, state validation, scaling decisions, API client |
| `config.py` | Every tunable parameter, each overridable by an env var of the same name |
| `main.tf` | Terraform that provisions the subscription/database (see [Terraform note](#terraform-drift-guard)) |

## Configuration

All parameters live in `config.py`; every one can be overridden with an environment variable of the same name.

| Parameter | Default | Description |
|---|---|---|
| `REDIS_CLOUD_API_KEY` | — | Account key → `x-api-key` header (console → Access Management → API Keys) |
| `REDIS_CLOUD_SECRET_KEY` | — | User secret key → `x-api-secret-key` header |
| `SUBSCRIPTION_ID` | — | Redis Cloud subscription ID |
| `DATABASE_ID` | — | Database ID within the subscription |
| `REDIS_URL` | *(empty)* | Optional `rediss://user:pass@endpoint:port` for a live PING health check before scaling; empty = skip |
| `SCALE_UP_THRESHOLD` | `0.70` | Utilization ratio that triggers scale-up |
| `SCALE_DOWN_THRESHOLD` | `0.30` | Utilization ratio that triggers scale-down |
| `SCALE_UP_FACTOR` | `1.5` | Scale-up multiplier (150% = add 50%) |
| `SCALE_DOWN_FACTOR` | `0.7` | Scale-down multiplier (70% = remove 30%) |
| `COOLDOWN_SECONDS` | `3600` | Quiet period after any scaling action (1 h) |
| `POLL_INTERVAL_SECONDS` | `60` | Seconds between utilization checks |
| `TASK_TIMEOUT_SECONDS` | `1800` | Max wait for an async resize task |
| `MIN_DATASET_GB` | `1.0` | Floor — never shrink below this |
| `MAX_DATASET_GB` | `500.0` | Ceiling — never grow above this |
| `SCALE_DOWN_FIT_RATIO` | `0.9` | Skip shrinking if stored data would exceed this fraction of the target size |
| `DRY_RUN` | `false` | Log decisions without calling the resize API |

## State validation

Run before **every** scaling decision (`validate_database_state`). Scaling is skipped, with the reason logged, unless all checks pass:

1. **Control plane** — database `status` must be exactly `active`. Any transitional state (`active-change-pending`, backups, imports, a resize already in flight) blocks scaling.
2. **Data sanity** — `datasetSizeInGb` (or legacy `memoryLimitInGb`) and `memoryUsedInMb` must be present and positive; utilization can't be computed otherwise.
3. **Data plane (optional)** — if `REDIS_URL` is set, the database must answer a `PING` within 5 seconds. Requires `pip install redis`.

## Safety guards

- **Hysteresis band** (30–70%): a scale-up to 1.5× lands utilization at ~47%, comfortably inside the band — no immediate reverse action.
- **Cooldown**: starts after every scaling action, *including failed ones*, so a failing resize is never retried in a tight loop.
- **Scale-down fit guard**: Redis Cloud rejects any resize below currently stored data. The script refuses a scale-down where data would exceed `SCALE_DOWN_FIT_RATIO` (90%) of the target.
- **Floor/ceiling clamps**: targets are clamped to `MIN_DATASET_GB` / `MAX_DATASET_GB`; a clamp that produces no change is logged and skipped.
- **Async task tracking**: the script waits for the resize task to reach `processing-completed` before resuming monitoring.

## Setup and usage

```bash
pip install requests redis          # redis only needed if REDIS_URL is set

export REDIS_CLOUD_API_KEY=<account-key>
export REDIS_CLOUD_SECRET_KEY=<user-secret-key>
export SUBSCRIPTION_ID=123456
export DATABASE_ID=987654

# 1. Observe decisions without resizing anything
DRY_RUN=1 python3 memory_autoscaler.py

# 2. Run for real
python3 memory_autoscaler.py
```

Sample output:

```
2026-07-13 10:00:00 INFO    size=15.0 GB  used=11.20 GB  utilization=74.7%
2026-07-13 10:00:00 INFO    Scaling UP: 15.0 GB -> 22.5 GB (utilization 74.7%)
2026-07-13 10:00:01 INFO    Resize task submitted: 8ab4...-f2 — waiting for completion
2026-07-13 10:04:12 INFO    Resize completed — cooldown started
2026-07-13 10:05:12 INFO    In cooldown — 58m 59s remaining
```

For production, run it under a process supervisor (systemd, ECS/EKS, or a small EC2 instance next to your Prometheus stack). The cooldown timer is held in memory, so a restart resets it — worst case one extra scaling action after a restart.

## Terraform drift guard

If the database is managed by Terraform (`main.tf` here), the autoscaler's resizes happen outside Terraform state. Add this to the `rediscloud_subscription_database` resource so `terraform apply` doesn't revert them:

```hcl
lifecycle {
  ignore_changes = [dataset_size_in_gb]
}
```

## API endpoints used

| Call | Purpose |
|---|---|
| `GET /subscriptions/{sub}/databases/{db}` | Read current size, `memoryUsedInMb`, status |
| `PUT /subscriptions/{sub}/databases/{db}` | Apply new `datasetSizeInGb` (returns `taskId`) |
| `GET /tasks/{taskId}` | Poll async resize until `processing-completed` |

## Limitations

- Scales **memory only** — throughput (`throughputMeasurement`) scaling can be added with the same `PUT` call.
- One database per process; run multiple instances (or extend the loop) for multiple databases.
- Redis Cloud **Pro** subscriptions only (Essentials uses the `/fixed/...` endpoints and fixed plan sizes).
- With replication enabled, `memoryUsedInMb` reflects dataset usage against `datasetSizeInGb`; total provisioned memory is ~2× the dataset size — the utilization math is unaffected.
- Shard **count** is not reduced by a memory scale-down (the engine can split shards online but not merge them); a large permanent shrink may warrant a new database + `ReplicaOf` migration.

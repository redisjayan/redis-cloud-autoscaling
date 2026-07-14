# Redis Cloud (Pro) on AWS with scalable sizing via Terraform
# -----------------------------------------------------------
# Redis Cloud has no native autoscaling toggle. Scaling = updating
# dataset_size_in_gb / throughput_measurement_value below. Redis Cloud
# applies these ONLINE (reshards without downtime).
#
# Auth: export REDISCLOUD_ACCESS_KEY and REDISCLOUD_SECRET_KEY
# (Redis Cloud console -> Access Management -> API Keys)

terraform {
  required_providers {
    rediscloud = {
      source = "RedisLabs/rediscloud"
    }
  }
}

provider "rediscloud" {}

# ---- Scaling knobs: change these (or have automation change them) ----
variable "dataset_size_in_gb" {
  type    = number
  default = 15
}

variable "throughput_ops" {
  description = "Throughput in operations per second"
  type        = number
  default     = 20000
}

# If true, Terraform ignores size/throughput changes made by an external
# autoscaler (Redis Cloud Autoscaler / Lambda) instead of reverting them.
variable "externally_autoscaled" {
  type    = bool
  default = false
}

data "rediscloud_payment_method" "card" {
  card_type = "Visa"
}

resource "rediscloud_subscription" "this" {
  name              = "prod-subscription"
  payment_method    = "credit-card"
  payment_method_id = data.rediscloud_payment_method.card.id
  memory_storage    = "ram"

  cloud_provider {
    provider = "AWS"
    region {
      region                       = "ap-south-1"
      multiple_availability_zones  = true
      networking_deployment_cidr   = "10.0.0.0/24"
      preferred_availability_zones = ["aps1-az1", "aps1-az2", "aps1-az3"]
    }
  }

  # Sizes the underlying cluster hardware at creation time.
  # Set this to your expected PEAK so autoscaling headroom exists
  # without forcing cluster re-provisioning.
  creation_plan {
    dataset_size_in_gb           = var.dataset_size_in_gb
    quantity                     = 1
    replication                  = true
    throughput_measurement_by    = "operations-per-second"
    throughput_measurement_value = var.throughput_ops
  }
}

resource "rediscloud_subscription_database" "cache" {
  subscription_id              = rediscloud_subscription.this.id
  name                         = "app-cache"
  dataset_size_in_gb           = var.dataset_size_in_gb
  throughput_measurement_by    = "operations-per-second"
  throughput_measurement_value = var.throughput_ops
  replication                  = true
  data_persistence             = "aof-every-1-second"

  # Fires when dataset reaches 80% of its limit — wire to your
  # monitoring / the autoscaler's Prometheus Alertmanager.
  alert {
    name  = "dataset-size"
    value = 80
  }

  # Drift guard when an external autoscaler owns sizing.
  # Terraform doesn't allow variables in ignore_changes, so flip this
  # block on manually if using the Redis Cloud Autoscaler:
  #
  # lifecycle {
  #   ignore_changes = [dataset_size_in_gb, throughput_measurement_value]
  # }
}

output "private_endpoint" {
  value = rediscloud_subscription_database.cache.private_endpoint
}

output "db_id" {
  description = "Use as dbId in Redis Cloud Autoscaler rules"
  value       = rediscloud_subscription_database.cache.db_id
}

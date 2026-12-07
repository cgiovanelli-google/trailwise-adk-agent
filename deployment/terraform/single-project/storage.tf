# Private GCS bucket for TrailWise artifacts and optional scrubbed completion logs.
# Uniform bucket-level access and enforced public access prevention ensure zero
# anonymous exposure, while the completions/ lifecycle rule enforces 30-day retention.
resource "google_storage_bucket" "trailwise_artifacts" {
  project                     = var.project_id
  name                        = "${var.project_id}-trailwise-artifacts"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age            = var.log_retention_days
      matches_prefix = ["completions/"]
    }
    action {
      type = "Delete"
    }
  }

  lifecycle_rule {
    condition {
      days_since_noncurrent_time = var.log_retention_days
      num_newer_versions         = 3
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.services]
}

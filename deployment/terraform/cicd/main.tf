terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.28"
    }
    google-beta = {
      source  = "hashicorp/google-beta"
      version = "~> 8.7"
    }
  }
}

provider "google" {
  project = var.cicd_runner_project_id
  region  = var.region
}

provider "google-beta" {
  project = var.cicd_runner_project_id
  region  = var.region
}

provider "google" {
  alias  = "api_bootstrap"
  region = var.region
}

locals {
  deploy_project_ids = {
    staging = var.staging_project_id
    prod    = var.prod_project_id
  }

  all_project_ids = toset([
    var.cicd_runner_project_id,
    var.staging_project_id,
    var.prod_project_id,
  ])

  bootstrap_services = [
    "serviceusage.googleapis.com",
    "cloudresourcemanager.googleapis.com",
  ]

  cicd_services = [
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "sts.googleapis.com",
  ]

  deploy_services = [
    "aiplatform.googleapis.com",
    "artifactregistry.googleapis.com",
    "bigquery.googleapis.com",
    "cloudtrace.googleapis.com",
    "dlp.googleapis.com",
    "iam.googleapis.com",
    "logging.googleapis.com",
    "modelarmor.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "telemetry.googleapis.com",
  ]

  # Minimal deterministic gzipped tar archive containing a placeholder Dockerfile.
  placeholder_source_b64 = "H4sIAAAAAAAC/+3SQQrCMBCF4aw9RS9gU2ixFxB3IniDkky1NCSSNp7fkJW4twj+3+YNbxazmWMws8RxcqK+pskOXVcy+8y8fJtL3/dtq6pGbSAt6xDzSfWfTtfLuUrL3pY/qB/zrbby1MaFZGPy2gS/DpOXqO/iXNgpAAAAAAAAAAAAAAAAAMBPeAHRcfMUACgAAA=="
  completion_hook_mode   = var.telemetry_content_tier == "scrubbed_gcs_bq" ? "upload" : "none"
}

resource "google_project_service" "bootstrap" {
  provider = google.api_bootstrap
  for_each = {
    for pair in setproduct(local.all_project_ids, local.bootstrap_services) :
    "${pair[0]}/${pair[1]}" => {
      project = pair[0]
      service = pair[1]
    }
  }

  project            = each.value.project
  service            = each.value.service
  disable_on_destroy = false
}

resource "google_project_service" "cicd_services" {
  for_each = toset(local.cicd_services)

  project            = var.cicd_runner_project_id
  service            = each.value
  disable_on_destroy = false

  depends_on = [google_project_service.bootstrap]
}

resource "google_project_service" "deploy_services" {
  for_each = {
    for pair in setproduct(keys(local.deploy_project_ids), local.deploy_services) :
    "${pair[0]}/${pair[1]}" => {
      project = local.deploy_project_ids[pair[0]]
      service = pair[1]
    }
  }

  project            = each.value.project
  service            = each.value.service
  disable_on_destroy = false

  depends_on = [google_project_service.bootstrap]
}

# Shared Artifact Registry Docker repository for immutable commit-SHA container images.
resource "google_artifact_registry_repository" "trailwise_containers" {
  project       = var.cicd_runner_project_id
  location      = var.region
  repository_id = "${var.project_name}-containers"
  description   = "Immutable commit-SHA container artifacts for TrailWise CI/CD deployments."
  format        = "DOCKER"

  cleanup_policies {
    id     = "keep-recent-versions"
    action = "KEEP"
    most_recent_versions {
      keep_count = 20
    }
  }

  depends_on = [google_project_service.cicd_services]
}

# Dedicated keyless CI/CD runner service account impersonated exclusively via GitHub OIDC WIF.
resource "google_service_account" "cicd_runner_sa" {
  project      = var.cicd_runner_project_id
  account_id   = "${var.project_name}-cicd"
  display_name = "TrailWise GitHub Actions Keyless Deployer"

  depends_on = [google_project_service.cicd_services]
}

resource "google_project_iam_member" "cicd_project_roles" {
  for_each = toset(var.cicd_project_roles)

  project = var.cicd_runner_project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.cicd_runner_sa.email}"
}

resource "google_project_iam_member" "deploy_project_cicd_roles" {
  for_each = {
    for pair in setproduct(keys(local.deploy_project_ids), var.deploy_project_cicd_roles) :
    "${pair[0]}/${pair[1]}" => {
      project = local.deploy_project_ids[pair[0]]
      role    = pair[1]
    }
  }

  project    = each.value.project
  role       = each.value.role
  member     = "serviceAccount:${google_service_account.cicd_runner_sa.email}"
  depends_on = [google_project_service.deploy_services]
}

# ==============================================================================
# Per-Environment Staging and Production Infrastructure
# ==============================================================================

resource "google_storage_bucket" "trailwise_artifacts" {
  for_each = local.deploy_project_ids

  project                     = each.value
  name                        = "${each.value}-trailwise-artifacts"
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

  depends_on = [google_project_service.deploy_services]
}

resource "google_bigquery_dataset" "trailwise_telemetry" {
  for_each = local.deploy_project_ids

  project                         = each.value
  dataset_id                      = "trailwise_telemetry_${each.key}"
  friendly_name                   = "TrailWise Telemetry (${each.key})"
  location                        = var.region
  default_partition_expiration_ms = 2592000000

  depends_on = [google_project_service.deploy_services]
}

# Omit expiration_time so the table remains indefinitely while daily partitions expire after 30 days.
resource "google_bigquery_table" "trailwise_agent_events" {
  for_each = local.deploy_project_ids

  project             = each.value
  dataset_id          = google_bigquery_dataset.trailwise_telemetry[each.key].dataset_id
  table_id            = "agent_events"
  deletion_protection = false

  time_partitioning {
    type          = "DAY"
    expiration_ms = 2592000000
  }
}

resource "google_logging_project_sink" "trailwise_genai_logs_to_bq" {
  for_each = local.deploy_project_ids

  name                   = "${var.project_name}-${each.key}-genai-logs"
  project                = each.value
  destination            = "bigquery.googleapis.com/projects/${each.value}/datasets/${google_bigquery_dataset.trailwise_telemetry[each.key].dataset_id}"
  filter                 = "labels.\"event.name\"=\"gen_ai.client.inference.operation.details\" OR jsonPayload.logger_name=~\"^app\\\\.\""
  unique_writer_identity = true

  bigquery_options {
    use_partitioned_tables = true
  }

  depends_on = [google_bigquery_dataset.trailwise_telemetry]
}

resource "google_bigquery_dataset_iam_member" "trailwise_logs_bq_writer" {
  for_each = local.deploy_project_ids

  project    = each.value
  dataset_id = google_bigquery_dataset.trailwise_telemetry[each.key].dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = google_logging_project_sink.trailwise_genai_logs_to_bq[each.key].writer_identity
}

resource "google_model_armor_template" "trailwise_guardrails" {
  for_each = local.deploy_project_ids

  project     = each.value
  location    = var.region
  template_id = "${var.model_armor_template_id}-${each.key}"

  filter_config {
    pi_and_jailbreak_filter_settings {
      filter_enforcement = "ENABLED"
      confidence_level   = "MEDIUM_AND_ABOVE"
    }

    rai_settings {
      rai_filters {
        filter_type      = "HATE_SPEECH"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
      rai_filters {
        filter_type      = "HARASSMENT"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
      rai_filters {
        filter_type      = "DANGEROUS"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
      rai_filters {
        filter_type      = "SEXUALLY_EXPLICIT"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
    }

    malicious_uri_filter_settings {
      filter_enforcement = "ENABLED"
    }

    sdp_settings {
      basic_config {
        filter_enforcement = "ENABLED"
      }
    }
  }

  template_metadata {
    log_template_operations = true
    log_sanitize_operations = true
  }

  depends_on = [google_project_service.deploy_services]
}

resource "google_secret_manager_secret" "gemini_api_key" {
  for_each = local.deploy_project_ids

  project   = each.value
  secret_id = "trailwise-gemini-api-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.deploy_services]
}

resource "google_secret_manager_secret" "mcp_oidc_audience" {
  for_each = local.deploy_project_ids

  project   = each.value
  secret_id = "trailwise-mcp-oidc-audience"

  replication {
    auto {}
  }

  depends_on = [google_project_service.deploy_services]
}

resource "google_vertex_ai_reasoning_engine" "app" {
  provider = google-beta
  for_each = local.deploy_project_ids

  project      = each.value
  region       = var.region
  display_name = "${var.project_name}-${each.key}"
  description  = "TrailWise ${each.key} deployment managed via Terraform and GitHub Actions."

  spec {
    agent_framework = var.agent_framework
    identity_type   = "AGENT_IDENTITY"

    deployment_spec {
      min_instances         = each.key == "prod" ? 1 : 0
      max_instances         = each.key == "prod" ? 10 : 3
      container_concurrency = 9

      resource_limits = {
        cpu    = "4"
        memory = "8Gi"
      }

      env {
        name  = "APP_ENV"
        value = each.key
      }

      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = "global"
      }

      env {
        name  = "GOOGLE_CLOUD_AGENT_ENGINE_LOCATION"
        value = var.region
      }

      env {
        name  = "ENABLE_ADK_WEB"
        value = "false"
      }

      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "True"
      }

      env {
        name  = "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY"
        value = "true"
      }

      env {
        name  = "OTEL_SERVICE_NAME"
        value = var.project_name
      }

      env {
        name  = "OTEL_SEMCONV_STABILITY_OPT_IN"
        value = "gen_ai_latest_experimental"
      }

      env {
        name  = "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"
        value = "NO_CONTENT"
      }

      env {
        name  = "OTEL_INSTRUMENTATION_GENAI_COMPLETION_HOOK"
        value = local.completion_hook_mode
      }

      env {
        name  = "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"
        value = "false"
      }

      env {
        name  = "OTEL_INSTRUMENTATION_GENAI_UPLOAD_FORMAT"
        value = "jsonl"
      }

      env {
        name  = "OTEL_INSTRUMENTATION_GENAI_UPLOAD_BASE_PATH"
        value = "gs://${google_storage_bucket.trailwise_artifacts[each.key].name}/completions"
      }

      env {
        name  = "LOGS_BUCKET_NAME"
        value = google_storage_bucket.trailwise_artifacts[each.key].name
      }

      env {
        name  = "PII_REDACTOR_MODE"
        value = "cloud_dlp"
      }

      env {
        name  = "GUARDRAIL_MODE"
        value = "model_armor"
      }

      env {
        name  = "MODEL_ARMOR_TEMPLATE"
        value = google_model_armor_template.trailwise_guardrails[each.key].name
      }

      env {
        name  = "OTEL_TO_CLOUD"
        value = "true"
      }

      env {
        name  = "BQ_ANALYTICS_DATASET_ID"
        value = google_bigquery_dataset.trailwise_telemetry[each.key].dataset_id
      }

      env {
        name  = "BQ_ANALYTICS_TABLE_ID"
        value = google_bigquery_table.trailwise_agent_events[each.key].table_id
      }
    }

    source_code_spec {
      inline_source {
        source_archive = local.placeholder_source_b64
      }
      image_spec {}
    }
  }

  lifecycle {
    ignore_changes = [
      spec[0].container_spec,
      spec[0].source_code_spec,
      spec[0].deployment_spec,
      spec[0].agent_card,
    ]
  }

  depends_on = [google_project_service.deploy_services]
}

resource "google_project_iam_member" "agent_identity_roles" {
  for_each = {
    for pair in setproduct(keys(local.deploy_project_ids), var.agent_identity_roles) :
    "${pair[0]}/${pair[1]}" => {
      env     = pair[0]
      project = local.deploy_project_ids[pair[0]]
      role    = pair[1]
    }
  }

  project = each.value.project
  role    = each.value.role
  member  = "principal://${google_vertex_ai_reasoning_engine.app[each.value.env].spec[0].effective_identity}"
}

resource "google_storage_bucket_iam_member" "agent_identity_artifacts_bucket" {
  for_each = local.deploy_project_ids

  bucket = google_storage_bucket.trailwise_artifacts[each.key].name
  role   = "roles/storage.objectAdmin"
  member = "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
}

resource "google_bigquery_dataset_iam_member" "agent_identity_telemetry_editor" {
  for_each = local.deploy_project_ids

  project    = each.value
  dataset_id = google_bigquery_dataset.trailwise_telemetry[each.key].dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
}

# Per-secret least-privilege bindings (zero project-wide secretAccessor grants).
resource "google_secret_manager_secret_iam_member" "agent_runtime_gemini_key_accessor" {
  for_each = local.deploy_project_ids

  project   = each.value
  secret_id = google_secret_manager_secret.gemini_api_key[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
}

resource "google_secret_manager_secret_iam_member" "agent_runtime_mcp_audience_accessor" {
  for_each = local.deploy_project_ids

  project   = each.value
  secret_id = google_secret_manager_secret.mcp_oidc_audience[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "principal://${google_vertex_ai_reasoning_engine.app[each.key].spec[0].effective_identity}"
}

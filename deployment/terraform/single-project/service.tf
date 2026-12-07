locals {
  # Minimal deterministic gzipped tar archive containing a placeholder Dockerfile.
  # Terraform provisions the authoritative Agent Runtime resource once; subsequent
  # `agents-cli deploy` executions update source_code_spec and deployment_spec in place.
  placeholder_source_b64 = "H4sIAAAAAAAC/+3SQQrCMBCF4aw9RS9gU2ixFxB3IniDkky1NCSSNp7fkJW4twj+3+YNbxazmWMws8RxcqK+pskOXVcy+8y8fJtL3/dtq6pGbSAt6xDzSfWfTtfLuUrL3pY/qB/zrbby1MaFZGPy2gS/DpOXqO/iXNgpAAAAAAAAAAAAAAAAAMBPeAHRcfMUACgAAA=="

  # Privacy-first metadata-only telemetry is enabled by default.
  # Set telemetry_content_tier = "scrubbed_gcs_bq" only when opting into the
  # scrubbed GCS completions offload and BigQuery completions_view analytics tier.
  completion_hook_mode = var.telemetry_content_tier == "scrubbed_gcs_bq" ? "upload" : "none"
}

# Regional Model Armor template wired into TrailWiseSafetyPlugin via MODEL_ARMOR_TEMPLATE.
resource "google_model_armor_template" "trailwise_guardrails" {
  project     = var.project_id
  location    = var.region
  template_id = "${var.model_armor_template_id}-${var.environment}"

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

  depends_on = [google_project_service.services]
}

resource "google_vertex_ai_reasoning_engine" "app" {
  provider     = google-beta
  project      = var.project_id
  region       = var.region
  display_name = "${var.project_name}-${var.environment}"
  description  = "TrailWise synthetic backcountry trip and permit concierge on Vertex AI Agent Runtime"

  spec {
    agent_framework = var.agent_framework
    identity_type   = "AGENT_IDENTITY"

    deployment_spec {
      min_instances         = var.environment == "prod" ? 1 : 0
      max_instances         = var.environment == "prod" ? 10 : 3
      container_concurrency = 9

      resource_limits = {
        cpu    = "4"
        memory = "8Gi"
      }

      env {
        name  = "APP_ENV"
        value = var.environment
      }

      # GOOGLE_CLOUD_PROJECT is injected by Agent Runtime and cannot be overridden here.
      # Gemini 3 preview models route through the global endpoint while Vertex AI Agent Engine
      # sessions and memory bank use the regional GOOGLE_CLOUD_AGENT_ENGINE_LOCATION.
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

      # Strict metadata-only telemetry defaults: zero raw prompts or completions in spans.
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
        value = "gs://${google_storage_bucket.trailwise_artifacts.name}/completions"
      }

      env {
        name  = "LOGS_BUCKET_NAME"
        value = google_storage_bucket.trailwise_artifacts.name
      }

      env {
        name  = "PII_REDACTOR_MODE"
        value = var.environment == "dev" ? "local" : "cloud_dlp"
      }

      env {
        name  = "GUARDRAIL_MODE"
        value = var.environment == "dev" ? "local" : "model_armor"
      }

      env {
        name  = "MODEL_ARMOR_TEMPLATE"
        value = google_model_armor_template.trailwise_guardrails.name
      }

      env {
        name  = "BQ_ANALYTICS_DATASET_ID"
        value = google_bigquery_dataset.trailwise_telemetry.dataset_id
      }

      env {
        name  = "BQ_ANALYTICS_TABLE_ID"
        value = google_bigquery_table.trailwise_agent_events.table_id
      }

      env {
        name  = "OTEL_TO_CLOUD"
        value = "true"
      }

      env {
        name  = "TRAILWISE_TAIL_SAMPLE_HEALTHY_RATIO"
        value = tostring(var.tail_sample_healthy_ratio)
      }

      dynamic "env" {
        for_each = var.mcp_server_url != "" ? [var.mcp_server_url] : []
        content {
          name  = "MCP_TRANSPORT"
          value = "streamable_http"
        }
      }

      dynamic "env" {
        for_each = var.mcp_server_url != "" ? [var.mcp_server_url] : []
        content {
          name  = "MCP_SERVER_URL"
          value = env.value
        }
      }
    }

    source_code_spec {
      inline_source {
        source_archive = local.placeholder_source_b64
      }
      image_spec {}
    }
  }

  # Allow `agents-cli deploy` to manage application code, runtime env vars, secrets,
  # and the published A2A agent card without Terraform reverting deployed revisions.
  lifecycle {
    ignore_changes = [
      spec[0].container_spec,
      spec[0].source_code_spec,
      spec[0].deployment_spec,
      spec[0].agent_card,
    ]
  }

  depends_on = [google_project_service.services]
}

# Secondary Deployment Target (Cloud Run + Cloud SQL):
# When deploying with `agents-cli scaffold enhance --deployment-target cloud_run --session-type cloud_sql`,
# provision `google_cloud_run_v2_service.app` running `app/fast_api_app.py` with the same
# metadata-only telemetry environment variables and bind per-secret IAM to `app_sa`.

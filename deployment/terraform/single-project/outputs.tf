output "project_number" {
  description = "Numeric Google Cloud project number for the target deployment project."
  value       = data.google_project.project.number
}

output "reasoning_engine_id" {
  description = "Resource ID of the provisioned Vertex AI Agent Runtime instance."
  value       = google_vertex_ai_reasoning_engine.app.id
}

output "reasoning_engine_name" {
  description = "Short engine name of the provisioned Vertex AI Agent Runtime instance."
  value       = google_vertex_ai_reasoning_engine.app.name
}

output "agent_identity_principal" {
  description = "Least-privilege Vertex AI Agent Identity principal granted runtime permissions."
  value       = "principal://${google_vertex_ai_reasoning_engine.app.spec[0].effective_identity}"
}

output "artifacts_bucket_name" {
  description = "Private GCS bucket for TrailWise artifacts and 30-day retention-bounded completions."
  value       = google_storage_bucket.trailwise_artifacts.name
}

output "telemetry_dataset_id" {
  description = "BigQuery telemetry dataset ID with 30-day default partition expiration."
  value       = google_bigquery_dataset.trailwise_telemetry.dataset_id
}

output "agent_events_table_id" {
  description = "Partitioned BigQuery agent_events table ID with 30-day partition expiration."
  value       = google_bigquery_table.trailwise_agent_events.table_id
}

output "gemini_api_key_secret_id" {
  description = "Secret Manager secret ID for out-of-band Gemini API key population."
  value       = google_secret_manager_secret.gemini_api_key.secret_id
}

output "mcp_oidc_audience_secret_id" {
  description = "Secret Manager secret ID for optional cloud MCP server OIDC audience."
  value       = google_secret_manager_secret.mcp_oidc_audience.secret_id
}

output "telemetry_content_tier" {
  description = "Active telemetry privacy tier (defaults to metadata_only)."
  value       = var.telemetry_content_tier
}

output "model_armor_template_name" {
  description = "Canonical Model Armor template resource name passed to MODEL_ARMOR_TEMPLATE."
  value       = google_model_armor_template.trailwise_guardrails.name
}

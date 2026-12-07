data "google_project" "project" {
  project_id = var.project_id

  depends_on = [google_project_service.bootstrap]
}

locals {
  agent_identity_member = "principal://${google_vertex_ai_reasoning_engine.app.spec[0].effective_identity}"
}

# Least-privilege project roles for the Vertex AI Agent Runtime identity.
# Project-wide roles/secretmanager.secretAccessor is forbidden and blocked by variables.tf validation.
resource "google_project_iam_member" "agent_identity_roles" {
  for_each = toset(var.agent_identity_roles)

  project = var.project_id
  role    = each.value
  member  = local.agent_identity_member
}

# Bucket-scoped access to the dedicated TrailWise artifacts and logs bucket only.
resource "google_storage_bucket_iam_member" "agent_identity_artifacts_bucket" {
  bucket = google_storage_bucket.trailwise_artifacts.name
  role   = "roles/storage.objectAdmin"
  member = local.agent_identity_member
}

# Dataset-scoped BigQuery writer access for optional BigQueryAgentAnalyticsPlugin events.
resource "google_bigquery_dataset_iam_member" "agent_identity_telemetry_editor" {
  project    = var.project_id
  dataset_id = google_bigquery_dataset.trailwise_telemetry.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = local.agent_identity_member
}

# Minimal Vertex AI platform service agent role required for Agent Runtime operations.
resource "google_project_iam_member" "vertex_sa_aiplatform_user" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = google_project_service_identity.vertex_sa.member

  depends_on = [google_project_service.services]
}

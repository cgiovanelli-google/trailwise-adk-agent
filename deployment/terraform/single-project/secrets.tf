# Empty Secret Manager secret shells managed by Terraform.
# Secret payload values must never enter Terraform state, .tfvars files, or Git.
# Populate versions out-of-band with:
#   printf '%s' "$GEMINI_API_KEY" | gcloud secrets versions add trailwise-gemini-api-key \
#     --project="$PROJECT_ID" --data-file=-

resource "google_secret_manager_secret" "gemini_api_key" {
  project   = var.project_id
  secret_id = "trailwise-gemini-api-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.services]
}

resource "google_secret_manager_secret" "mcp_oidc_audience" {
  project   = var.project_id
  secret_id = "trailwise-mcp-oidc-audience"

  replication {
    auto {}
  }

  depends_on = [google_project_service.services]
}

# Primary Target (Vertex AI Agent Runtime):
# Bind roles/secretmanager.secretAccessor per named secret exclusively to the
# Agent Runtime identity (effective_identity), never at project scope.
resource "google_secret_manager_secret_iam_member" "agent_runtime_gemini_key_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.gemini_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "principal://${google_vertex_ai_reasoning_engine.app.spec[0].effective_identity}"
}

resource "google_secret_manager_secret_iam_member" "agent_runtime_mcp_audience_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.mcp_oidc_audience.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "principal://${google_vertex_ai_reasoning_engine.app.spec[0].effective_identity}"
}

# Secondary Target (Cloud Run option):
# Bind the same per-secret role to serviceAccount:${google_service_account.app_sa.email}
# when deploying with `--deployment-target cloud_run --session-type cloud_sql`.

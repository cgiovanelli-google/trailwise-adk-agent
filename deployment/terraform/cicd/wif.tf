# Keyless GitHub Actions authentication via Google Cloud Workload Identity Federation (WIF).
# Zero static JSON service account keys are created or stored in GitHub Secrets.

data "google_project" "cicd_project" {
  project_id = var.cicd_runner_project_id

  depends_on = [google_project_service.bootstrap]
}

resource "google_iam_workload_identity_pool" "github_pool" {
  project                   = var.cicd_runner_project_id
  workload_identity_pool_id = "${var.project_name}-github-pool"
  display_name              = "TrailWise GitHub Actions WIF Pool"
  description               = "Federated OIDC identity pool authorizing GitHub Actions runs for TrailWise."

  depends_on = [google_project_service.cicd_services]
}

resource "google_iam_workload_identity_pool_provider" "github_provider" {
  project                            = var.cicd_runner_project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github_pool.workload_identity_pool_id
  workload_identity_pool_provider_id = "${var.project_name}-github-oidc"
  display_name                       = "TrailWise GitHub OIDC Provider"
  description                        = "OIDC provider restricted strictly to the TrailWise GitHub repository."

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }

  attribute_mapping = {
    "google.subject"             = "assertion.sub"
    "attribute.actor"            = "assertion.actor"
    "attribute.repository"       = "assertion.repository"
    "attribute.repository_owner" = "assertion.repository_owner"
    "attribute.ref"              = "assertion.ref"
    "attribute.environment"      = "assertion.environment"
  }

  # Restrict OIDC token exchange exclusively to this repository.
  attribute_condition = "assertion.repository == '${var.repository_owner}/${var.repository_name}'"

  depends_on = [google_project_service.cicd_services]
}

resource "google_service_account_iam_member" "github_wif_user" {
  service_account_id = google_service_account.cicd_runner_sa.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.cicd_project.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github_pool.workload_identity_pool_id}/attribute.repository/${var.repository_owner}/${var.repository_name}"

  depends_on = [google_iam_workload_identity_pool_provider.github_provider]
}

resource "google_service_account_iam_member" "github_wif_token_creator" {
  service_account_id = google_service_account.cicd_runner_sa.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "principalSet://iam.googleapis.com/projects/${data.google_project.cicd_project.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github_pool.workload_identity_pool_id}/attribute.repository/${var.repository_owner}/${var.repository_name}"

  depends_on = [google_iam_workload_identity_pool_provider.github_provider]
}

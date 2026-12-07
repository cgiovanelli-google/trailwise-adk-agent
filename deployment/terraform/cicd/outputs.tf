output "workload_identity_provider" {
  description = "Full Workload Identity Provider resource name for google-github-actions/auth@v2 (configure as STAGING_WIF_PROVIDER and PROD_WIF_PROVIDER)."
  value       = "projects/${data.google_project.cicd_project.number}/locations/global/workloadIdentityPools/${google_iam_workload_identity_pool.github_pool.workload_identity_pool_id}/providers/${google_iam_workload_identity_pool_provider.github_provider.workload_identity_pool_provider_id}"
}

output "workload_identity_pool_id" {
  description = "Short Workload Identity Pool ID."
  value       = google_iam_workload_identity_pool.github_pool.workload_identity_pool_id
}

output "workload_identity_provider_id" {
  description = "Short Workload Identity Provider ID."
  value       = google_iam_workload_identity_pool_provider.github_provider.workload_identity_pool_provider_id
}

output "cicd_runner_service_account" {
  description = "Keyless CI/CD deployer service account email (configure as STAGING_DEPLOYER_SA and PROD_DEPLOYER_SA)."
  value       = google_service_account.cicd_runner_sa.email
}

output "artifact_registry_repository" {
  description = "Docker Artifact Registry repository URL for commit-SHA container images."
  value       = "${var.region}-docker.pkg.dev/${var.cicd_runner_project_id}/${google_artifact_registry_repository.trailwise_containers.repository_id}"
}

output "reasoning_engine_ids" {
  description = "Map of Vertex AI Agent Runtime resource IDs by environment."
  value = {
    for env, engine in google_vertex_ai_reasoning_engine.app : env => engine.id
  }
}

output "agent_identity_principals" {
  description = "Map of least-privilege Agent Identity principals by environment."
  value = {
    for env, engine in google_vertex_ai_reasoning_engine.app :
    env => "principal://${engine.spec[0].effective_identity}"
  }
}

output "artifacts_buckets" {
  description = "Map of private GCS artifact and logs bucket names by environment."
  value = {
    for env, bucket in google_storage_bucket.trailwise_artifacts : env => bucket.name
  }
}

output "telemetry_datasets" {
  description = "Map of BigQuery telemetry dataset IDs by environment."
  value = {
    for env, ds in google_bigquery_dataset.trailwise_telemetry : env => ds.dataset_id
  }
}

output "model_armor_template_names" {
  description = "Map of canonical Model Armor template resource names by environment."
  value = {
    for env, tmpl in google_model_armor_template.trailwise_guardrails : env => tmpl.name
  }
}

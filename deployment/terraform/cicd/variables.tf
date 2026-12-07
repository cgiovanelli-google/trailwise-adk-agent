variable "cicd_runner_project_id" {
  description = "Google Cloud project ID hosting Workload Identity Federation, Artifact Registry, and the CI/CD deployer service account (placeholder example: trailwise-cicd)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.cicd_runner_project_id))
    error_message = "cicd_runner_project_id must be a valid 6 to 30 character lowercase Google Cloud project ID."
  }
}

variable "staging_project_id" {
  description = "Google Cloud project ID for the TrailWise staging environment (placeholder example: trailwise-staging)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.staging_project_id))
    error_message = "staging_project_id must be a valid 6 to 30 character lowercase Google Cloud project ID."
  }
}

variable "prod_project_id" {
  description = "Google Cloud project ID for the TrailWise production environment (placeholder example: trailwise-prod)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.prod_project_id))
    error_message = "prod_project_id must be a valid 6 to 30 character lowercase Google Cloud project ID."
  }
}

variable "region" {
  description = "Primary Google Cloud region for staging, production, and Artifact Registry."
  type        = string
  default     = "us-central1"

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be a valid Google Cloud region identifier such as us-central1."
  }
}

variable "project_name" {
  description = "Short DNS-compatible service name used for resource naming and OTEL_SERVICE_NAME."
  type        = string
  default     = "trailwise-adk-agent"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,30}[a-z0-9]$", var.project_name))
    error_message = "project_name must be lowercase letters, digits, and hyphens only."
  }
}

variable "repository_owner" {
  description = "GitHub user or organization owning the public repository (placeholder example: your-github-org)."
  type        = string
  default     = "your-github-org"
}

variable "repository_name" {
  description = "GitHub repository name authorized to exchange OIDC tokens via Workload Identity Federation."
  type        = string
  default     = "trailwise-adk-agent"
}

variable "agent_framework" {
  description = "Agent framework identifier registered with Vertex AI Agent Runtime."
  type        = string
  default     = "google-adk"
}

variable "model_armor_template_id" {
  description = "Base Model Armor template identifier provisioned per deployment environment."
  type        = string
  default     = "trailwise-guardrails"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,60}[a-z0-9]$", var.model_armor_template_id))
    error_message = "model_armor_template_id must be lowercase letters, digits, and hyphens only."
  }
}

variable "telemetry_content_tier" {
  description = "Privacy tier for GenAI telemetry across staging and production. Defaults to metadata_only."
  type        = string
  default     = "metadata_only"

  validation {
    condition     = contains(["metadata_only", "scrubbed_gcs_bq"], var.telemetry_content_tier)
    error_message = "telemetry_content_tier must be either metadata_only or scrubbed_gcs_bq."
  }
}

variable "log_retention_days" {
  description = "Automatic GCS retention window in days for objects under completions/."
  type        = number
  default     = 30

  validation {
    condition     = var.log_retention_days >= 1 && var.log_retention_days <= 365
    error_message = "log_retention_days must be between 1 and 365 days."
  }
}

variable "agent_identity_roles" {
  description = "Least-privilege project roles granted to each environment's Vertex AI Agent Identity principal."
  type        = list(string)
  default = [
    "roles/aiplatform.user",
    "roles/cloudtrace.agent",
    "roles/monitoring.metricWriter",
    "roles/logging.logWriter",
    "roles/dlp.user",
    "roles/modelarmor.user",
  ]

  validation {
    condition = !anytrue([
      for role in var.agent_identity_roles : contains([
        "roles/secretmanager.secretAccessor",
        "roles/secretmanager.admin",
        "roles/owner",
        "roles/editor",
      ], role)
    ])
    error_message = "Project-wide secretAccessor, secretmanager.admin, owner, and editor roles are forbidden in agent_identity_roles."
  }
}

variable "cicd_project_roles" {
  description = "Least-privilege roles granted to the CI/CD runner service account in the CI/CD project."
  type        = list(string)
  default = [
    "roles/artifactregistry.writer",
    "roles/cloudbuild.builds.builder",
    "roles/logging.logWriter",
    "roles/storage.objectAdmin",
  ]

  validation {
    condition = !anytrue([
      for role in var.cicd_project_roles : contains([
        "roles/secretmanager.secretAccessor",
        "roles/owner",
        "roles/editor",
      ], role)
    ])
    error_message = "Over-privileged roles are forbidden in cicd_project_roles."
  }
}

variable "deploy_project_cicd_roles" {
  description = "Least-privilege roles granted to the CI/CD runner service account in staging and production projects for keyless deployment and telemetry verification."
  type        = list(string)
  default = [
    "roles/aiplatform.user",
    "roles/aiplatform.admin",
    "roles/run.developer",
    "roles/cloudtrace.user",
    "roles/monitoring.viewer",
    "roles/logging.viewer",
    "roles/iam.serviceAccountUser",
  ]

  validation {
    condition = !anytrue([
      for role in var.deploy_project_cicd_roles : contains([
        "roles/secretmanager.secretAccessor",
        "roles/owner",
        "roles/editor",
      ], role)
    ])
    error_message = "Over-privileged roles are forbidden in deploy_project_cicd_roles."
  }
}

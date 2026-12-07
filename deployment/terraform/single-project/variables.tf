variable "project_id" {
  description = "Target Google Cloud project ID for the TrailWise single-project deployment (placeholder example: your-gcp-project-id)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid 6 to 30 character lowercase Google Cloud project ID."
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

variable "region" {
  description = "Google Cloud region for Vertex AI Agent Runtime, GCS artifacts, and BigQuery telemetry."
  type        = string
  default     = "us-central1"

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be a valid Google Cloud region identifier such as us-central1."
  }
}

variable "environment" {
  description = "Logical runtime environment name controlling telemetry dataset naming and guardrail/DLP modes."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of dev, staging, or prod."
  }
}

variable "agent_framework" {
  description = "Agent framework identifier registered with Vertex AI Agent Runtime."
  type        = string
  default     = "google-adk"
}

variable "telemetry_content_tier" {
  description = "Privacy tier for GenAI telemetry. Defaults to metadata_only so zero raw prompts or completions are stored; set scrubbed_gcs_bq to enable optional GCS completions offload and BigQuery completions_view."
  type        = string
  default     = "metadata_only"

  validation {
    condition     = contains(["metadata_only", "scrubbed_gcs_bq"], var.telemetry_content_tier)
    error_message = "telemetry_content_tier must be either metadata_only or scrubbed_gcs_bq."
  }
}

variable "log_retention_days" {
  description = "Automatic retention period in days for GCS completions objects and noncurrent object versions."
  type        = number
  default     = 30

  validation {
    condition     = var.log_retention_days >= 1 && var.log_retention_days <= 365
    error_message = "log_retention_days must be between 1 and 365 days."
  }
}

variable "tail_sample_healthy_ratio" {
  description = "Uniform sampling ratio for routine healthy traces (errors, HITL pauses, critic revisions, and guardrail blocks are always sampled at 100%)."
  type        = number
  default     = 0.10

  validation {
    condition     = var.tail_sample_healthy_ratio >= 0.0 && var.tail_sample_healthy_ratio <= 1.0
    error_message = "tail_sample_healthy_ratio must be between 0.0 and 1.0."
  }
}

variable "agent_identity_roles" {
  description = "Least-privilege project-level IAM roles granted to the Vertex AI Agent Runtime identity. Project-wide Secret Manager roles and basic Owner/Editor roles are forbidden."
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
    error_message = "Project-wide secretAccessor, secretmanager.admin, owner, and editor roles are forbidden in agent_identity_roles; bind Secret Manager access per secret in secrets.tf."
  }
}

variable "mcp_server_url" {
  description = "Optional authenticated Streamable HTTP URL for the cloud-deployed Cascadia Parks MCP server."
  type        = string
  default     = ""
}

variable "model_armor_template_id" {
  description = "Model Armor template identifier provisioned for prompt and response safety screening."
  type        = string
  default     = "trailwise-guardrails"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,60}[a-z0-9]$", var.model_armor_template_id))
    error_message = "model_armor_template_id must be lowercase letters, digits, and hyphens only."
  }
}

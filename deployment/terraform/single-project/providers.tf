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
    time = {
      source  = "hashicorp/time"
      version = "~> 0.12"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

provider "google-beta" {
  project = var.project_id
  region  = var.region
}

# Used only to enable bootstrap APIs (Service Usage and Cloud Resource Manager)
# before project-billed service enablement runs.
provider "google" {
  alias  = "api_bootstrap"
  region = var.region
}

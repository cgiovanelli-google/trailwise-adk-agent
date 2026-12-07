# Remote Terraform state for the multi-environment CI/CD root.
# Provision a versioned GCS bucket before applying, or run `agents-cli infra cicd`
# to initialize and maintain the state bucket automatically.
terraform {
  required_version = ">= 1.7.0"

  backend "gcs" {
    bucket = "trailwise-tfstate-placeholder"
    prefix = "trailwise/cicd"
  }
}

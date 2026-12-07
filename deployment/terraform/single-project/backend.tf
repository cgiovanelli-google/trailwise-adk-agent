# Remote Terraform state stored in a versioned Google Cloud Storage bucket.
# Update the bucket name to your pre-created state bucket, or run
# `agents-cli infra cicd` to generate and manage the bucket automatically.
terraform {
  required_version = ">= 1.7.0"

  backend "gcs" {
    bucket = "trailwise-tfstate-placeholder"
    prefix = "trailwise/single-project"
  }
}

variable "project_id" {
  description = "Google Cloud project ID for the Wedding Planner deployment."
  type        = string

  validation {
    condition     = length(trimspace(var.project_id)) > 0
    error_message = "project_id must not be empty."
  }
}

variable "region" {
  description = "Google Cloud region for Vertex AI Agent Engine, Model Armor, and DLP."
  type        = string
  default     = "us-central1"

  validation {
    condition     = length(trimspace(var.region)) > 0
    error_message = "region must not be empty."
  }
}

variable "environment" {
  description = "Deployment environment name (dev, staging, or prod)."
  type        = string
  default     = "staging"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "agent_display_name" {
  description = "Display name for the Vertex AI Agent Engine Reasoning Engine."
  type        = string
  default     = "virtual-wedding-planner"
}

variable "artifact_registry_repository_id" {
  description = "Artifact Registry repository ID for agent build artifacts."
  type        = string
  default     = "wedding-planner-agents"
}

variable "staging_bucket_name" {
  description = "Optional explicit GCS staging bucket name; defaults to <project_id>-wedding-planner-staging-<environment>."
  type        = string
  default     = ""
}

variable "planner_model" {
  description = "Gemini Pro-tier model ID used by the Coordinator agent."
  type        = string
  default     = "gemini-3.1-pro-preview"
}

variable "worker_model" {
  description = "Gemini Flash-tier model ID used by search specialists, Guest List agent, and Memory Bank."
  type        = string
  default     = "gemini-3.5-flash"
}

variable "sheets_secret_id" {
  description = "Base Secret Manager secret ID holding the Google Sheets service account JSON."
  type        = string
  default     = "wedding-planner-sheets-sa-key"
}

variable "github_repository" {
  description = "GitHub repository (owner/name) permitted to deploy via Workload Identity Federation."
  type        = string
  default     = "eric-lyons/wedding-planner-adk-agent"
}

variable "wif_pool_id" {
  description = "Workload Identity Pool ID for GitHub Actions OIDC."
  type        = string
  default     = "github-actions-pool"
}

variable "wif_provider_id" {
  description = "Workload Identity Provider ID for GitHub Actions OIDC."
  type        = string
  default     = "github-actions-oidc"
}

variable "enable_model_armor" {
  description = "Whether to provision regional Model Armor and Cloud DLP templates."
  type        = bool
  default     = true
}

variable "labels" {
  description = "Common resource labels applied to provisioned GCP resources."
  type        = map(string)
  default = {
    app        = "wedding-planner"
    managed_by = "terraform"
  }
}

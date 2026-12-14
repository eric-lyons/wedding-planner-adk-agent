output "reasoning_engine_id" {
  description = "Full resource name of the Vertex AI Agent Engine Reasoning Engine."
  value       = google_vertex_ai_reasoning_engine.wedding_planner.id
}

output "runtime_service_account_email" {
  description = "Least-privilege service account email used by the ADK runtime."
  value       = google_service_account.agent_runtime.email
}

output "cicd_deployer_service_account_email" {
  description = "Service account email impersonated by GitHub Actions during deployment."
  value       = google_service_account.cicd_deployer.email
}

output "workload_identity_provider" {
  description = "Full Workload Identity Provider resource name for google-github-actions/auth."
  value       = google_iam_workload_identity_pool_provider.github_oidc.name
}

output "staging_bucket_url" {
  description = "GCS staging bucket URL used by adk deploy agent_engine."
  value       = "gs://${google_storage_bucket.staging.name}"
}

output "artifact_registry_repository" {
  description = "Artifact Registry repository path for agent builds."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.agent_repo.repository_id}"
}

output "sheets_credentials_secret_name" {
  description = "Secret Manager secret resource name for the Google Sheets service account JSON."
  value       = google_secret_manager_secret.sheets_service_account.name
}

output "model_armor_template_name" {
  description = "Regional Model Armor template resource name when Model Armor is enabled."
  value       = var.enable_model_armor ? google_model_armor_template.wedding_guard[0].name : ""
}

output "cloud_dlp_inspect_template_name" {
  description = "Cloud DLP inspect template resource name when Model Armor is enabled."
  value       = var.enable_model_armor ? google_data_loss_prevention_inspect_template.wedding_pii[0].name : ""
}

output "cloud_dlp_deidentify_template_name" {
  description = "Cloud DLP de-identify template resource name when Model Armor is enabled."
  value       = var.enable_model_armor ? google_data_loss_prevention_deidentify_template.wedding_pii[0].name : ""
}

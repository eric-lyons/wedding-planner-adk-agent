resource "google_secret_manager_secret" "sheets_service_account" {
  project   = var.project_id
  secret_id = "${var.sheets_secret_id}-${var.environment}"
  labels    = merge(var.labels, { environment = var.environment })

  replication {
    auto {}
  }

  depends_on = [google_project_service.enabled]
}

resource "google_secret_manager_secret_iam_member" "runtime_sheets_secret_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.sheets_service_account.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.agent_runtime.member
}

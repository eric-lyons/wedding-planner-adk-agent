locals {
  runtime_runtime_roles = toset([
    "roles/aiplatform.user",
    "roles/modelarmor.user",
    "roles/dlp.user",
    "roles/cloudtrace.agent",
    "roles/logging.logWriter",
    "roles/artifactregistry.reader",
  ])

  cicd_project_roles = toset([
    "roles/aiplatform.admin",
    "roles/artifactregistry.writer",
    "roles/serviceusage.serviceUsageConsumer",
  ])
}

resource "google_service_account" "agent_runtime" {
  project      = var.project_id
  account_id   = "wedding-planner-run-${var.environment}"
  display_name = "Wedding Planner Agent Engine Runtime (${var.environment})"
  description  = "Least-privilege runtime identity for the Wedding Planner ADK agent."

  depends_on = [google_project_service.enabled]
}

resource "google_project_iam_member" "agent_runtime_roles" {
  for_each = local.runtime_runtime_roles

  project = var.project_id
  role    = each.value
  member  = google_service_account.agent_runtime.member
}

resource "google_project_service_identity" "modelarmor" {
  provider = google-beta

  project = var.project_id
  service = "modelarmor.googleapis.com"

  depends_on = [google_project_service.enabled]
}

resource "google_project_iam_member" "modelarmor_dlp_user" {
  project = var.project_id
  role    = "roles/dlp.user"
  member  = "serviceAccount:${google_project_service_identity.modelarmor.email}"

  depends_on = [google_project_service_identity.modelarmor]
}

resource "google_service_account" "cicd_deployer" {
  project      = var.project_id
  account_id   = "wedding-planner-cd-${var.environment}"
  display_name = "Wedding Planner GitHub Actions Deployer (${var.environment})"
  description  = "Deploy identity impersonated by GitHub Actions via Workload Identity Federation."

  depends_on = [google_project_service.enabled]
}

resource "google_project_iam_member" "cicd_deployer_roles" {
  for_each = local.cicd_project_roles

  project = var.project_id
  role    = each.value
  member  = google_service_account.cicd_deployer.member
}

resource "google_service_account_iam_member" "cicd_act_as_runtime" {
  service_account_id = google_service_account.agent_runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = google_service_account.cicd_deployer.member
}

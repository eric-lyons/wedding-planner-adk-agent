locals {
  resolved_staging_bucket_name = (
    length(trimspace(var.staging_bucket_name)) > 0
    ? var.staging_bucket_name
    : "${var.project_id}-wedding-planner-staging-${var.environment}"
  )
}

resource "google_artifact_registry_repository" "agent_repo" {
  project       = var.project_id
  location      = var.region
  repository_id = "${var.artifact_registry_repository_id}-${var.environment}"
  description   = "Container and package artifacts for the Wedding Planner ADK agent."
  format        = "DOCKER"
  labels        = merge(var.labels, { environment = var.environment })

  depends_on = [google_project_service.enabled]
}

resource "google_storage_bucket" "staging" {
  project                     = var.project_id
  name                        = local.resolved_staging_bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = merge(var.labels, { environment = var.environment })

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      age = 30
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_storage_bucket_iam_member" "runtime_staging_reader" {
  bucket = google_storage_bucket.staging.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.agent_runtime.member
}

resource "google_storage_bucket_iam_member" "cicd_staging_admin" {
  bucket = google_storage_bucket.staging.name
  role   = "roles/storage.objectAdmin"
  member = google_service_account.cicd_deployer.member
}

resource "google_vertex_ai_reasoning_engine" "wedding_planner" {
  provider = google-beta

  project      = var.project_id
  region       = var.region
  display_name = "${var.agent_display_name}-${var.environment}"
  description  = "Virtual Wedding Planner multi-agent ADK runtime with Memory Bank and HITL."

  spec {
    agent_framework = "google-adk"
    service_account = google_service_account.agent_runtime.email
  }

  context_spec {
    memory_bank_config {
      generation_config {
        model = "projects/${var.project_id}/locations/${var.region}/publishers/google/models/${var.worker_model}"
      }
      ttl_config {
        default_ttl = "15552000s"
      }
    }
  }

  lifecycle {
    ignore_changes = [spec[0].source_code_spec]
  }

  depends_on = [
    google_project_service.enabled,
    google_project_iam_member.agent_runtime_roles,
    google_storage_bucket_iam_member.runtime_staging_reader,
  ]
}

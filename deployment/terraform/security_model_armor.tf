resource "google_data_loss_prevention_inspect_template" "wedding_pii" {
  count = var.enable_model_armor ? 1 : 0

  parent       = "projects/${var.project_id}/locations/${var.region}"
  template_id  = "wedding-planner-pii-inspect-${var.environment}"
  display_name = "Wedding Planner PII Inspect (${var.environment})"
  description  = "Inspects phone numbers, emails, street addresses, and personal names."

  inspect_config {
    min_likelihood = "POSSIBLE"

    info_types {
      name = "PHONE_NUMBER"
    }
    info_types {
      name = "EMAIL_ADDRESS"
    }
    info_types {
      name = "STREET_ADDRESS"
    }
    info_types {
      name = "PERSON_NAME"
    }
    info_types {
      name = "CREDIT_CARD_NUMBER"
    }
    info_types {
      name = "US_SOCIAL_SECURITY_NUMBER"
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_data_loss_prevention_deidentify_template" "wedding_pii" {
  count = var.enable_model_armor ? 1 : 0

  parent       = "projects/${var.project_id}/locations/${var.region}"
  template_id  = "wedding-planner-pii-deid-${var.environment}"
  display_name = "Wedding Planner PII De-identify (${var.environment})"
  description  = "Replaces guest contact PII with typed placeholders before logging or memory storage."

  deidentify_config {
    info_type_transformations {
      transformations {
        info_types {
          name = "PHONE_NUMBER"
        }
        primitive_transformation {
          replace_config {
            new_value {
              string_value = "[REDACTED_PHONE]"
            }
          }
        }
      }

      transformations {
        info_types {
          name = "EMAIL_ADDRESS"
        }
        primitive_transformation {
          replace_config {
            new_value {
              string_value = "[REDACTED_EMAIL]"
            }
          }
        }
      }

      transformations {
        info_types {
          name = "STREET_ADDRESS"
        }
        primitive_transformation {
          replace_config {
            new_value {
              string_value = "[REDACTED_ADDRESS]"
            }
          }
        }
      }

      transformations {
        info_types {
          name = "PERSON_NAME"
        }
        primitive_transformation {
          replace_config {
            new_value {
              string_value = "[REDACTED_NAME]"
            }
          }
        }
      }
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_model_armor_template" "wedding_guard" {
  count    = var.enable_model_armor ? 1 : 0
  provider = google-beta

  project     = var.project_id
  location    = var.region
  template_id = "wedding-planner-guard-${var.environment}"
  labels      = merge(var.labels, { environment = var.environment })

  filter_config {
    pi_and_jailbreak_filter_settings {
      filter_enforcement = "ENABLED"
      confidence_level   = "MEDIUM_AND_ABOVE"
    }

    malicious_uri_filter_settings {
      filter_enforcement = "ENABLED"
    }

    rai_settings {
      rai_filters {
        filter_type      = "HATE_SPEECH"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
      rai_filters {
        filter_type      = "HARASSMENT"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
      rai_filters {
        filter_type      = "DANGEROUS"
        confidence_level = "MEDIUM_AND_ABOVE"
      }
    }

    sdp_settings {
      advanced_config {
        inspect_template    = google_data_loss_prevention_inspect_template.wedding_pii[0].name
        deidentify_template = google_data_loss_prevention_deidentify_template.wedding_pii[0].name
      }
    }
  }

  template_metadata {
    enforcement_type = "INSPECT_AND_BLOCK"
  }

  depends_on = [
    google_project_service.enabled,
    google_project_iam_member.modelarmor_dlp_user,
  ]
}

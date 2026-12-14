# Virtual Wedding Planner (Google ADK Agent)

A multi-agent **Concierge Agents** track assistant built with Google Agent Development Kit (ADK-Python 2.16+) and deployable to Vertex AI Agent Engine. It coordinates wedding planning preferences, live Google Search discovery for venues and vendors, and human-confirmed Google Sheets guest list management with three-layer PII redaction.

> **Synthetic Data Notice:** This public repository contains synthetic sample guests, fake 555 phone numbers, fictional street addresses, and placeholder configuration values only. Never commit `.env`, `terraform.tfvars`, service account JSON keys, or real personal guest contact data.

## Problem and Solution

Couples planning a wedding spend hours repeating the same constraints (city, target date, guest count, budget, and style) across separate searches for venues, photographers, florists, and DJs, then re-typing guest contact details into spreadsheets by hand. Context gets lost between planning sessions, and spreadsheet edits carry real risk of accidental overwrites or leaked personal contact details.

The Virtual Wedding Planner solves this with a multi-agent ADK system:
- Remembers wedding constraints across sessions (`user:` state, history compaction, and async PII-scrubbed Memory Bank ingestion).
- Runs live Google Searches for venues and parallel searches for photographers, florists, and DJs via a non-deprecated ADK `Workflow` graph (`START` -> parallel workers -> `JoinNode`).
- Manages a 7-column guest list spreadsheet (`Full Name`, `Street Address`, `Phone Number`, `Email`, `Side / Group`, `RSVP Status`, `Dietary Notes`) behind explicit human-in-the-loop (HITL) tool confirmation pauses (`require_confirmation=True` + `ResumabilityConfig`).
- Protects guest privacy across three independent layers: Model Armor + Cloud DLP screening on live turns, field-aware and regex PII scrubbing on structured JSON logs and async memory ingestion, and OpenTelemetry span payload exclusion (`ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS=false`).

## Architecture

```mermaid
flowchart TD
    User([User]) --> App[ADK App: Resumable and Compacted]
    App --> Guard[Model Armor + WeddingObservabilityPlugin]
    Guard --> Coord[Coordinator Agent - Pro Tier]

    Coord -->|AgentTool| Venue[Venue Finder - Flash + Google Search]
    Coord -->|Workflow Tool| WF[Vendor Discovery Workflow]
    Coord -->|Resumable Sub-Agent| Guest[Guest List Agent - Flash]

    subgraph Parallel Vendor Fan-Out
        WF --> Photo[Photographer Finder - Flash]
        WF --> Florist[Florist Finder - Flash]
        WF --> DJ[DJ Finder - Flash]
        Photo --> Join[JoinNode + Merge Shortlist]
        Florist --> Join
        DJ --> Join
    end

    Guest -->|Human Confirmation| Sheets[Wedding Guest Tools]
    Sheets --> Adapter[SheetsAdapter: Google Sheets or Local Mock]
    Adapter -.->|Runtime Fetch| Secrets[Google Cloud Secret Manager]

    App --> Sess[Vertex AI Sessions / SQLite]
    App -.->|Async PII-Scrubbed Task| Mem[Vertex AI Memory Bank / SQLite]
    App -.->|OTel Spans, No Raw PII| Trace[Cloud Trace and Cloud Logging]
```

See [docs/PLAN.md](docs/PLAN.md) for the full design specification and build plan.

## 19-Criteria AgentOps Traceability

| Category | Criterion | Implementation Path | Verification |
| :--- | :--- | :--- | :--- |
| Tool and Interface | Comprehensive Tool Docstrings | [profile_tools.py](wedding_planner/tools/profile_tools.py), [guest_tools.py](wedding_planner/tools/guest_tools.py) | [test_tools_and_sheets.py](tests/unit/test_tools_and_sheets.py) |
| Tool and Interface | Descriptive Naming | [guest_tools.py](wedding_planner/tools/guest_tools.py) (`create_guest_list_spreadsheet`, `add_wedding_guests`, `update_wedding_guest_contact`, `remove_wedding_guest`, `list_wedding_guests`) | [test_tools_and_sheets.py](tests/unit/test_tools_and_sheets.py) |
| Tool and Interface | Explicit JSON Schemas | [models.py](wedding_planner/schemas/models.py), [errors.py](wedding_planner/schemas/errors.py) | [test_phase0_foundation.py](tests/test_phase0_foundation.py) |
| Tool and Interface | Guided Error Handling | `ToolErrorPayload` with `recovery_hint` in [errors.py](wedding_planner/schemas/errors.py), [guest_tools.py](wedding_planner/tools/guest_tools.py) | [test_tools_and_sheets.py](tests/unit/test_tools_and_sheets.py), [test_eval_suite.py](tests/eval/test_eval_suite.py) |
| Context and Memory | Robust System Instructions | [constitutions.py](wedding_planner/prompts/constitutions.py) | [test_agent_orchestration.py](tests/unit/test_agent_orchestration.py) |
| Context and Memory | History Compaction | `EventsCompactionConfig` + `LlmEventSummarizer` in [agent.py](wedding_planner/agent.py) | [test_agent_orchestration.py](tests/unit/test_agent_orchestration.py) |
| Context and Memory | Persistent Session State | `create_session_service` in [services.py](wedding_planner/memory/services.py) (`VertexAiSessionService` / SQLite) | [test_agent_orchestration.py](tests/unit/test_agent_orchestration.py) |
| Context and Memory | Async Memory Operations | `schedule_scrubbed_memory_ingestion` + `create_memory_service` in [services.py](wedding_planner/memory/services.py) | [test_observability_and_privacy.py](tests/unit/test_observability_and_privacy.py) |
| Orchestration | Multi-Agent Patterns | [agent.py](wedding_planner/agent.py), [venue_finder.py](wedding_planner/sub_agents/venue_finder.py), [vendor_workflow.py](wedding_planner/sub_agents/vendor_workflow.py), [guest_agent.py](wedding_planner/sub_agents/guest_agent.py) | [test_agent_orchestration.py](tests/unit/test_agent_orchestration.py) |
| Orchestration | Strategic Model Routing | `PLANNER_MODEL` (Pro) vs `WORKER_MODEL` (Flash) in [config.py](wedding_planner/config.py) & [agent.py](wedding_planner/agent.py) | [test_agent_orchestration.py](tests/unit/test_agent_orchestration.py) |
| Orchestration | Guardrails and Policy Plugins | [guardrails.py](wedding_planner/plugins/guardrails.py) (`ModelArmorPlugin`, `ReflectAndRetryToolPlugin`, `evaluate_vendor_shortlist`) | [test_observability_and_privacy.py](tests/unit/test_observability_and_privacy.py) |
| Orchestration | Human-in-the-Loop Hooks | `require_confirmation=True` in [guest_tools.py](wedding_planner/tools/guest_tools.py) + `ResumabilityConfig` in [agent.py](wedding_planner/agent.py) | [test_agent_orchestration.py](tests/unit/test_agent_orchestration.py), [test_eval_suite.py](tests/eval/test_eval_suite.py) |
| Observability | Structured JSON Logging | `WeddingObservabilityPlugin` (`structlog`) in [observability.py](wedding_planner/plugins/observability.py) | [test_observability_and_privacy.py](tests/unit/test_observability_and_privacy.py) |
| Observability | Intent vs. Outcome Capture | `before_tool_callback` (`tool_intent`) & `after_tool_callback`/`on_tool_error_callback` (`tool_outcome`) in [observability.py](wedding_planner/plugins/observability.py) | [test_observability_and_privacy.py](tests/unit/test_observability_and_privacy.py) |
| Observability | Distributed Tracing | `configure_telemetry` in [observability.py](wedding_planner/plugins/observability.py) + `--otel_to_cloud` in [deploy.yml](.github/workflows/deploy.yml) | [test_observability_and_privacy.py](tests/unit/test_observability_and_privacy.py) |
| Observability | PII Redaction | [pii_scrubber.py](wedding_planner/plugins/pii_scrubber.py), `scrub_events_for_memory` in [services.py](wedding_planner/memory/services.py), [security_model_armor.tf](deployment/terraform/security_model_armor.tf) | [test_observability_and_privacy.py](tests/unit/test_observability_and_privacy.py), [test_eval_suite.py](tests/eval/test_eval_suite.py) |
| Infra and CI/CD | Automated Evaluation Suites | [wedding_planner.evalset.json](tests/eval/wedding_planner.evalset.json), [test_config.json](tests/eval/test_config.json), [test_eval_suite.py](tests/eval/test_eval_suite.py) | [ci.yml](.github/workflows/ci.yml) |
| Infra and CI/CD | Infrastructure as Code | [deployment/terraform/](deployment/terraform/versions.tf) (`google` / `google-beta`, Agent Engine, DLP, Model Armor, WIF) | [ci.yml](.github/workflows/ci.yml) (`terraform fmt -check`) |
| Infra and CI/CD | Secure Secret Management | [secret_manager.py](wedding_planner/tools/secret_manager.py), [secrets.tf](deployment/terraform/secrets.tf), [wif_cicd.tf](deployment/terraform/wif_cicd.tf) | [test_tools_and_sheets.py](tests/unit/test_tools_and_sheets.py), [ci.yml](.github/workflows/ci.yml) |

## Quickstart: Local `adk web` and Offline Mock Sheets

You can run the full agent locally with zero Google Cloud billing or Workspace credentials using the built-in `LocalMockSheetsAdapter` (writes JSON + CSV files into `.mock_sheets/`) and SQLite session/memory persistence.

1. **Create a virtual environment and install dependencies:**

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[dev,gcp]"
   ```

2. **Configure local environment variables:**

   ```bash
   cp .env.example .env
   ```

   Set `GOOGLE_API_KEY` in `.env` for live Gemini calls (leave `SHEETS_BACKEND=mock`, `SESSION_BACKEND=sqlite`, and `MEMORY_BACKEND=sqlite` for local offline storage). If using Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=true`), note that Gemini 3 models (such as `gemini-3.1-pro-preview`) currently use `GOOGLE_CLOUD_LOCATION=global`.

3. **Run the offline test and evaluation suite (no API key required):**

   ```bash
   ruff check .
   mypy wedding_planner
   pytest -v
   ```

4. **Launch the interactive ADK Dev UI:**

   ```bash
   adk web .
   ```

   Select `wedding_planner` in the browser UI. Guest spreadsheet creation and updates will pause for your approval and write local JSON/CSV workbooks under `.mock_sheets/`.

5. **Run live ADK evaluations (optional, requires `GOOGLE_API_KEY` or Vertex AI auth):**

   ```bash
   RUN_LIVE_ADK_EVALS=1 pytest tests/eval/test_eval_suite.py -m live_eval -v
   ```

## Production Deployment (Terraform + Vertex AI Agent Engine)

The repository follows `agents-cli` (`agent-starter-pack`) Vertex AI Agent Engine conventions and separates declarative infrastructure provisioning from CI/CD agent code updates.

1. **Provision GCP infrastructure with Terraform:**

   ```bash
   cp deployment/terraform/terraform.tfvars.example deployment/terraform/terraform.tfvars
   # Edit deployment/terraform/terraform.tfvars with your project_id, region, and github_repository
   terraform -chdir=deployment/terraform init
   terraform -chdir=deployment/terraform plan
   terraform -chdir=deployment/terraform apply
   ```

   This provisions:
   - Required APIs (`aiplatform`, `modelarmor`, `dlp`, `secretmanager`, `cloudtrace`, `logging`, `artifactregistry`, `sheets`, `drive`)
   - Least-privilege runtime and CI/CD service accounts plus `roles/dlp.user` for the Model Armor service agent
   - Secret Manager secret (`wedding-planner-sheets-sa-key-<env>`) with secret-scoped accessor IAM
   - Cloud DLP inspect/de-identify templates and regional Model Armor template
   - Artifact Registry repository, GCS staging bucket, and `google_vertex_ai_reasoning_engine` with Memory Bank configured
   - GitHub Actions Workload Identity Federation (`wif_cicd.tf`)

2. **Add the Google Sheets service account JSON to Secret Manager (out-of-band):**

   ```bash
   gcloud secrets versions add wedding-planner-sheets-sa-key-staging \
     --data-file=/path/to/sheets-sa.json
   ```

3. **Verify Gemini models and deploy via ADK CLI (or GitHub Actions CD):**

   Gemini 3 models on Vertex AI currently use `GOOGLE_CLOUD_LOCATION=global` (for example, when verifying `gemini-3.1-pro-preview`).

   ```bash
   python -c "from wedding_planner.config import verify_regional_models; print(verify_regional_models('YOUR_PROJECT_ID', 'global'))"

   adk deploy agent_engine \
     --project="YOUR_PROJECT_ID" \
     --region="us-central1" \
     --display_name="virtual-wedding-planner-staging" \
     --service_account="wedding-planner-run-staging@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
     --otel_to_cloud \
     --update_if_exists \
     wedding_planner
   ```

   On pushes to `main`, [deploy.yml](.github/workflows/deploy.yml) authenticates via Workload Identity Federation (`google-github-actions/auth@v2`), checks regional Gemini model availability, deploys to `staging`, and waits for manual environment approval before deploying to `production`.

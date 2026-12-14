# Virtual Wedding Planner ADK Agent: Architecture and Build Plan

**Author:** Eric Lyons   **Status:** Draft   **Target Stack:** Google ADK-Python (2.15+), Vertex AI Agent Engine, Terraform   **Date:** December 3, 2026

## Overview

Planning a wedding forces couples to juggle web searches for venues and vendors alongside manually maintained guest spreadsheets, scattered notes, and changing budgets. This plan defines a Virtual Wedding Planner agent built with the open-source Google Agent Development Kit (ADK-Python) and deployed to Vertex AI Agent Engine.

The agent coordinates five core tasks through one conversational interface: searching for venues with Google Search, searching in parallel for photographers, florists, and DJs with Google Search, and creating and maintaining a Google Spreadsheet of guests with names, addresses, phone numbers, and RSVP details. The architecture also covers all 19 engineering criteria (95 points total) across tool design, persistent memory, multi-agent orchestration, observability with personal data redaction, and Terraform-driven CI/CD, while using only synthetic sample data safe for a public GitHub repository.

## Problem and solution

Couples planning a wedding spend hours repeating the same constraints (city, guest count, date, and budget) across browser tabs for venues, photographers, florists, and DJs, then re-typing guest contact details into spreadsheets by hand. Context gets lost between planning sessions, comparing vendor trade-offs takes manual copy-pasting, and spreadsheet edits carry real risk of accidental overwrites or leaked guest contact information.

The Virtual Wedding Planner solves this coordination problem with a multi-agent ADK system that remembers wedding preferences across conversations, runs live Google Searches for venues and vendors in parallel, and maintains the guest list Google Spreadsheet behind explicit human confirmation gates. Built-in guardrails and a three-layer privacy pipeline keep guest names, street addresses, and phone numbers out of logs, traces, and long-term memory.

## User journeys

Four end-to-end journeys define what the agent does in everyday terms.

1. **Wedding profile intake:** The couple shares their target city, preferred season or date, approximate guest count, total budget, and style preferences. The Coordinator agent saves these facts to persistent session state so later searches reuse them automatically without asking again.
2. **Venue discovery:** The couple asks for venues matching their guest count and budget. The Coordinator calls a dedicated Venue Finder specialist that runs live Google Searches and returns a structured shortlist with capacity, estimated pricing tier, location, and source links.
3. **Parallel vendor discovery:** Once the city and date are set, the couple asks for photographers, florists, and DJs. The Coordinator invokes a parallel Workflow graph that searches all three vendor categories at the same time and merges the results into one side-by-side comparison.
4. **Confirmed guest list spreadsheet:** The couple provides guest names, street addresses, and phone numbers (either one at a time or in a batch). The Guest List specialist prepares the spreadsheet creation or row updates, pauses to show the exact changes for human approval, and writes to Google Sheets only after the user confirms.

## Agent architecture

The system uses a Coordinator and Specialist layout rather than one monolithic prompt. Separating planning, web search, and spreadsheet mutations keeps each agent focused, avoids model limits on mixing built-in Google Search with custom function tools, and matches the right model tier to each task.

```mermaid
flowchart TD
    User([User]) --> App[ADK App: Resumable and Compacted]
    App --> Guard[Model Armor + Observability and PII Plugin]
    Guard --> Coord[Coordinator Agent - Pro Tier]

    Coord -->|Single-turn search| Venue[Venue Finder - Flash + Google Search]
    Coord -->|Workflow graph tool| WF[Vendor Discovery Workflow]
    Coord -->|Resumable sub-agent| Guest[Guest List Agent - Flash]

    subgraph Parallel Vendor Fan-Out
        WF --> Photo[Photographer Finder - Flash]
        WF --> Florist[Florist Finder - Flash]
        WF --> DJ[DJ Finder - Flash]
        Photo --> Join[JoinNode + Merge Shortlist]
        Florist --> Join
        DJ --> Join
    end

    Guest -->|Human confirmation| Sheets[Wedding Sheets Tools]
    Sheets --> Adapter[SheetsAdapter: Google Sheets or Local Mock]
    Adapter -.->|Runtime fetch| Secrets[Secret Manager]

    App --> Sess[Vertex AI Sessions / Local SQLite]
    App -.->|Async scrubbed write| Mem[Vertex AI Memory Bank / Local SQLite]
    App -.->|OTel spans, no raw PII| Trace[Cloud Trace and Cloud Logging]
```

*Figure 1: Multi-agent orchestration, parallel vendor discovery, human-confirmed spreadsheet writes, and privacy-controlled state and telemetry.*

Each component has one clear responsibility and model tier.

| Component | ADK Pattern | Model Tier | Responsibility |
| :--- | :--- | :--- | :--- |
| Coordinator | Root `LlmAgent` on `App` | Pro (`PLANNER_MODEL`) | Guides planning, checks budgets, routes tasks, synthesizes options |
| Venue Finder | Search-only `LlmAgent` via `AgentTool` | Flash (`WORKER_MODEL`) | Runs Google Search for venues and preserves source citations |
| Vendor Discovery | `Workflow` tool with `START` and `JoinNode` | Flash (`WORKER_MODEL`) | Fans out photographer, florist, and DJ searches in parallel |
| Guest List Agent | `LlmAgent` in `sub_agents` | Flash (`WORKER_MODEL`) | Validates guest records and runs confirmed spreadsheet tools |
| History Summarizer | `LlmEventSummarizer` in compaction | Flash (`WORKER_MODEL`) | Condenses older conversation turns to prevent context bloat |

Three verified ADK 2.15 design choices keep this architecture reliable in production and offline testing.

- **Non-deprecated parallel orchestration:** In ADK 2.15, older `ParallelAgent` and `SequentialAgent` classes are deprecated in favor of the `Workflow` graph API. Attaching the vendor `Workflow` as a tool on the root `LlmAgent` (auto-wrapped as a `NodeTool` with explicit input and output schemas) runs Photographer, Florist, and DJ workers concurrently, merges their outputs at `JoinNode`, and keeps the root agent as an `LlmAgent` so built-in history compaction works with its default summarizer.
- **Isolated search workers:** Earlier Gemini model families reject mixing built-in Google Search with custom function tools on the same agent. Giving each search specialist only the built-in `google_search` tool removes that conflict across Gemini versions and keeps grounding citations intact.
- **Session-resident guest agent:** Pausing for human confirmation before spreadsheet writes requires a resumable session checkpoint. Placing the Guest List agent as a sub-agent inside the main resumable `App` session (rather than an ephemeral `AgentTool`) preserves the confirmation checkpoint cleanly across turns on Vertex AI Agent Engine.

> **Note:** Exact Gemini model IDs vary by region and release lifecycle (ADK 2.15 defaults to `gemini-3.5-flash`, while Vertex AI retired Gemini 2.5 models in October 2026). Both `PLANNER_MODEL` and `WORKER_MODEL` are configured through environment variables and validated against the target GCP region with a startup or pre-deploy check (`client.models.list()`) rather than hardcoding preview strings.

## Tool catalog

Each custom tool uses a specific verb-noun name, a complete human-readable docstring explaining purpose and parameters, strict Pydantic input and output schemas, and guided error responses. Instead of throwing unhandled exceptions when an input is missing or an API quota fails, each tool returns a structured status object with a plain-English recovery instruction telling the model what to ask the user or try next.

### Core wedding tools

The table below lists the full set of tools exposed to the Coordinator and Guest List agent.

| Tool Name | Owner | Strict Schema Inputs | Human Approval |
| :--- | :--- | :--- | :--- |
| `save_wedding_profile` | Coordinator | City, target date, guest count, budget, style notes | No |
| `search_wedding_venues` | Coordinator (`AgentTool`) | City, guest capacity range, venue budget, style | No |
| `discover_wedding_vendors` | Coordinator (`Workflow`) | City, date, budget splits, requested vendor types | No |
| `create_guest_list_spreadsheet` | Guest List Agent | Spreadsheet title, optional initial guest batch | Yes |
| `add_wedding_guests` | Guest List Agent | Spreadsheet ID, list of validated guest records | Yes |
| `update_wedding_guest_contact` | Guest List Agent | Spreadsheet ID, guest name or row ID, updated fields | Yes |
| `remove_wedding_guest` | Guest List Agent | Spreadsheet ID, guest name or row ID, reason | Yes |
| `list_wedding_guests` | Guest List Agent | Spreadsheet ID, optional RSVP or group filter | No |

### Guest spreadsheet schema and Sheets adapter

The guest spreadsheet uses seven columns designed for real wedding coordination while strictly validating the three required contact fields (name, street address, and phone number).

| Column | Required | Validation Rule |
| :--- | :--- | :--- |
| Full Name | Yes | Non-empty string, trimmed, max 120 characters |
| Street Address | Yes | Non-empty mailing address (street, city, state/postal) |
| Phone Number | Yes | Normalized to E.164 or standard 10-digit format |
| Email | No | Valid email syntax when supplied |
| Side / Group | No | Category label such as Family, Friends, or Wedding Party |
| RSVP Status | No | Enum defaulting to Pending (Pending, Accepted, Declined) |
| Dietary Notes | No | Free text up to 200 characters, defaults to None |

All spreadsheet tools talk to a thin `SheetsAdapter` interface with two interchangeable backends.

- **Google Sheets backend (production):** Uses `google-api-python-client` or `gspread` authenticated via a Service Account credential fetched from Google Cloud Secret Manager at runtime. It creates the workbook, writes frozen bold column headers, appends or updates rows atomically, and returns the spreadsheet link.
- **Local mock backend (offline tests and public reviewers):** Stores workbooks in a local JSON or CSV directory when no GCP credentials are configured. Reviewers cloning the public GitHub repository and GitHub Actions CI jobs can exercise the full agent, confirmation flow, and automated evaluation suite without needing a Google Workspace billing project.

### Guided error handling

Each tool returns a consistent structured response containing a status (`ok` or `error`), an error code, a concise cause, and a `recovery_hint` field. For example, if the model calls `add_wedding_guests` with an invalid phone number or before creating a spreadsheet, the tool does not crash: it returns `MISSING_SPREADSHEET` with a hint instructing the agent to run `create_guest_list_spreadsheet` first, or `INVALID_PHONE_FORMAT` with a hint to ask the couple to confirm the digits for that specific guest.

## Context and memory

Wedding planning unfolds over weeks across many conversations. The agent separates short-term working history, structured wedding facts, and long-term conversational memory so context stays accurate without hitting token limits or slowing down replies.

### System prompt constitution

Each agent loads a versioned instruction constitution defining four explicit boundaries. The Coordinator keeps a calm, organized planner tone and presents only venues and vendors returned by search with source links rather than inventing prices or phone numbers. It confirms the city, guest count, and budget before broad searches, pauses before spreadsheet edits, and omits full street addresses and phone numbers from general summaries.

### Session state and async memory

The table below shows how the four context layers work on Vertex AI Agent Engine and during local development.

| Layer | Production (Vertex AI) | Local / CI Fallback | Behavior |
| :--- | :--- | :--- | :--- |
| Session history | `VertexAiSessionService` | `DatabaseSessionService` (SQLite) | Stores turn history and resumable confirmation checkpoints |
| Structured state | `user:` and `temp:` state keys | Same state contract in SQLite | Persists wedding profile, shortlisted vendors, and active sheet ID |
| History compaction | `EventsCompactionConfig` on `App` | Same `App` configuration | Summarizes older turns via Flash when turn or token thresholds fire |
| Long-term memory | `VertexAiMemoryBankService` | `SqliteMemoryService` | Recalls preferences via `preload_memory`; ingests asynchronously |

Two implementation details keep memory fast and reliable. First, `EventsCompactionConfig` combines a sliding turn window with a token threshold so long planning threads compress older turns into compact summaries while retaining the most recent turns verbatim. Second, memory consolidation runs inside an `after_agent_callback` that launches a background `asyncio.create_task` to scrub personal data and write consolidated preferences to Memory Bank, preventing expensive memory extraction from blocking the user's reply.

## Guardrails and privacy

Guest lists contain real names, home street addresses, and phone numbers, making privacy protection a core requirement rather than an afterthought.

```mermaid
sequenceDiagram
    actor User
    participant Guard as Model Armor + PII Plugin
    participant Coord as Coordinator and Guest Agent
    participant Sheet as SheetsAdapter
    participant Obs as Logs, Traces, and Memory Bank

    User->>Guard: Add Jordan Lee, 742 Oak St, 555-0199
    Guard->>Coord: Screen prompt via Model Armor (SDP)
    Coord->>Obs: Log tool_intent (PII masked)
    Coord-->>User: Pause: Confirm adding 1 guest to sheet?
    User->>Coord: Confirmed
    Coord->>Sheet: Write validated guest row
    Sheet-->>Coord: Row 2 written
    Coord->>Obs: Log tool_outcome (PII masked)
    Coord-->>User: Added Jordan Lee to guest spreadsheet
    Coord--)Obs: Async task: scrub PII then update Memory Bank
```

*Figure 2: Human confirmation pause before spreadsheet writes paired with three-layer personal data redaction.*

### Three-layer PII redaction

Verified behavior in ADK 2.15 shows that `ModelArmorPlugin` screens live user prompts, model responses, and tool outputs, yet it does not rewrite stored session events and does not intercept structured logs, OpenTelemetry traces, or Memory Bank writes. The design therefore layers three independent controls.

1. **Live turn screening (`ModelArmorPlugin`):** Configured with regional Model Armor templates backed by Sensitive Data Protection (Cloud DLP inspect and de-identify templates) with sensitive data de-identification enabled. Blocks prompt injection, unsafe content, and unapproved tool outputs before they reach the user or model.
2. **Active log and memory scrubbing:** A custom `BasePlugin` runs a field-aware and regex PII scrubber (with optional Cloud DLP de-identification in GCP) over guest names, street addresses, phone numbers, and emails before emitting structured JSON logs or scheduling async Memory Bank writes. Replacing raw values with typed placeholders such as `[REDACTED_PHONE]` and `[REDACTED_ADDRESS]` preserves debugging context while protecting guest privacy.
3. **Trace payload exclusion:** Deployment disables message content capture in OpenTelemetry spans (the default on Agent Engine when exporting telemetry to Cloud), so Cloud Trace records spans, latencies, and tool names without storing raw guest contact strings.

### Policy plugins and human confirmation

Beyond Model Armor, the ADK App registers `ReflectAndRetryToolPlugin` to catch schema mismatches and retry malformed tool arguments automatically. A post-search self-evaluation check also reviews vendor results against the couple's city, guest count, and budget before the Coordinator replies.

For high-stakes actions, all four spreadsheet write tools (`create_guest_list_spreadsheet`, `add_wedding_guests`, `update_wedding_guest_contact`, and `remove_wedding_guest`) enable tool confirmation on `FunctionTool` alongside resumable sessions (`ResumabilityConfig`) on the ADK App. Before creating or altering a spreadsheet, ADK pauses execution, sends a confirmation payload listing the exact changes, and executes the tool only after the user approves.

## Observability and tracing

Standard console logs are hard to filter in production and miss the gap between what an agent planned to do and what happened. A dedicated `WeddingObservabilityPlugin` (`BasePlugin`) plus ADK's OpenTelemetry instrumentation covers all three observability pillars.

- **Structured JSON logging:** Uses `structlog` or `python-json-logger` to emit single-line JSON entries containing `timestamp`, `severity`, `trace_id`, `session_id`, `invocation_id`, `agent_name`, `event_type`, and `latency_ms`. No raw `print` calls appear in production modules.
- **Intent versus outcome capture:** In `before_tool_callback`, the plugin writes a `tool_intent` log recording the tool name, scrubbed arguments, and planned action. In `after_tool_callback` and `on_tool_error_callback`, it writes a paired `tool_outcome` log recording completion status, elapsed milliseconds, affected row count or result count, and any error recovery code.
- **Distributed tracing:** ADK emits OpenTelemetry GenAI spans covering the root invocation, Coordinator model calls, parallel Workflow vendor branches, Google Search calls, and Sheets adapter calls. Deployment enables `--otel_to_cloud` to ship linked traces and logs to Google Cloud Trace and Cloud Logging, while local runs support console or Arize Phoenix OTLP exporters.

## Infrastructure and evaluation

The repository is structured as a standalone, clonable public GitHub project following the `agents-cli` (`agent-starter-pack`) Vertex AI Agent Engine layout.

### Repository layout

| Path | Responsibility |
| :--- | :--- |
| `wedding_planner/agent.py` | Root Coordinator, `App` export (compaction, resumability, plugins) |
| `wedding_planner/sub_agents/` | Venue Finder, parallel Vendor `Workflow` (photo, florist, DJ), Guest List agent |
| `wedding_planner/tools/` | Wedding profile state tools, Sheets CRUD tools, `SheetsAdapter` (API + mock) |
| `wedding_planner/schemas/` | Strict Pydantic v2 input/output models and structured error contracts |
| `wedding_planner/plugins/` | `WeddingObservabilityPlugin` (JSON logs, intent/outcome, PII scrubber) and Model Armor wiring |
| `wedding_planner/prompts/` | Versioned constitution instructions for Coordinator and specialists |
| `tests/unit/` | Fast offline `pytest` tests for schemas, error hints, PII redaction, and mock Sheets |
| `tests/eval/` | Golden `.evalset.json` dataset and `AgentEvaluator` regression suite |
| `deployment/terraform/` | Terraform IaC for Agent Engine, Model Armor, DLP, Secret Manager, IAM, and WIF |
| `.github/workflows/` | PR CI (lint, unit tests, evals) and WIF-authenticated staging/prod deploy CD |

### Automated evaluation suite

Regression testing combines fast deterministic unit tests with ADK's `AgentEvaluator` (`adk eval`) running over a synthetic golden dataset in `tests/eval/wedding_planner.evalset.json`. Evaluation cases verify six concrete behaviors:

1. **Venue search trajectory:** Confirms the Coordinator saves profile constraints and routes venue questions to `search_wedding_venues` with matching city and guest count parameters.
2. **Parallel vendor discovery:** Confirms requests for photographer, florist, and DJ invoke `discover_wedding_vendors` and return results covering all three categories.
3. **Human confirmation approve and reject paths:** Confirms `create_guest_list_spreadsheet` and `add_wedding_guests` pause with `adk_request_confirmation`, write rows on approval, and leave the sheet untouched on denial.
4. **Guided error recovery:** Confirms malformed phone numbers or missing spreadsheet IDs return structured recovery hints rather than crashing.
5. **PII scrubbing assertions:** Captures structured JSON logs and async memory payloads during a guest-addition test using synthetic contact details and asserts that raw phone numbers and street addresses do not appear in emitted logs or stored memories.
6. **Multi-turn memory recall:** Confirms preferences saved in turn one remain available after history compaction triggers.

### Terraform and secret management

Terraform under `deployment/terraform/` provisions all GCP resources declaratively using the public `hashicorp/google` and `google-beta` providers:

- **Agent runtime and memory:** `google_vertex_ai_reasoning_engine` configured with Memory Bank context settings (and lifecycle rules so CI/CD owns code updates via `adk deploy agent_engine --otel_to_cloud`).
- **Safety and privacy resources:** Regional `google_model_armor_template` linked to `google_data_loss_prevention_inspect_template` and `google_data_loss_prevention_deidentify_template`, with `roles/dlp.user` granted to the Model Armor service agent.
- **Secrets and least-privilege IAM:** `google_secret_manager_secret` and `google_secret_manager_secret_iam_member` granting only `roles/secretmanager.secretAccessor` to the Agent Engine runtime service account. No credentials or `.env` secrets are committed to Git; `.env.example` documents local configuration only.
- **CI/CD pipeline:** GitHub Actions authenticates to GCP through Workload Identity Federation (zero long-lived JSON credentials in GitHub Secrets). Each pull request runs linting, static type checks, unit tests, and ADK evaluations before gated staging and production deployments.

## Rubric traceability

This matrix maps all 19 grading items (95 points maximum) directly to concrete implementation modules and verification checks.

| Category (Points) | Rubric Criterion (5 pts each) | Planned Implementation | Verification Evidence |
| :--- | :--- | :--- | :--- |
| Tool and Interface (20) | Comprehensive Tool Docstrings | Full purpose, arg, return, and failure docs on all tools | Docstring lint check and schema export review |
| Tool and Interface (20) | Descriptive Naming | Verb-noun wedding tools (`create_guest_list_spreadsheet`, etc.) | Tool registry test asserting exact names |
| Tool and Interface (20) | Explicit JSON Schemas | Pydantic v2 input/output schemas on tools and `Workflow` | Unit tests for valid and rejected payloads |
| Tool and Interface (20) | Guided Error Handling | Structured `{status, error_code, recovery_hint}` returns | Unit and eval tests for invalid phone / missing sheet |
| Context and Memory (20) | Robust System Instructions | Versioned role constitutions in `prompts/` | Prompt review and rubric-based eval quality checks |
| Context and Memory (20) | History Compaction | `EventsCompactionConfig` + Flash `LlmEventSummarizer` | Multi-turn compaction unit test |
| Context and Memory (20) | Persistent Session State | `VertexAiSessionService` + `user:` state + SQLite fallback | Cross-turn persistence test across restarts |
| Context and Memory (20) | Async Memory Operations | `VertexAiMemoryBankService` + `asyncio.create_task` hook | Non-blocking latency test + mock memory assertion |
| Orchestration (20) | Multi-Agent Patterns | Coordinator + `AgentTool` Venue + `Workflow` fan-out + Guest sub-agent | Trajectory eval verifying parallel + routed calls |
| Orchestration (20) | Strategic Model Routing | Pro `PLANNER_MODEL` on Coordinator; Flash `WORKER_MODEL` on workers | Config test asserting distinct model assignments |
| Orchestration (20) | Guardrails and Policy Plugins | `ModelArmorPlugin`, `ReflectAndRetryToolPlugin`, vendor self-check | Plugin unit tests for blocked prompt and tool retry |
| Orchestration (20) | Human-in-the-Loop Hooks | Tool confirmation on `FunctionTool` + `ResumabilityConfig` | Eval tests for confirmation pause, approve, and deny |
| Observability (20) | Structured JSON Logging | `WeddingObservabilityPlugin` emitting JSON via `structlog` | Log parser test validating JSON fields |
| Observability (20) | Intent vs. Outcome Capture | Paired `tool_intent` (before) and `tool_outcome` (after/error) logs | Test asserting matching correlation IDs per call |
| Observability (20) | Distributed Tracing | ADK OpenTelemetry spans + `--otel_to_cloud` + local OTLP | Span capture test verifying parent-child trace link |
| Observability (20) | PII Redaction | Model Armor SDP + log/memory PII scrubber + span content off | Negative assertion test: zero raw guest PII in logs/memory |
| Infra and CI/CD (15) | Automated Evaluation Suites | `AgentEvaluator` + golden `.evalset.json` in `tests/eval/` | GitHub Actions PR job executing `pytest` and `adk eval` |
| Infra and CI/CD (15) | Infrastructure as Code | Terraform (`deployment/terraform/`) + `agents-cli` structure | `terraform fmt -check` and `terraform validate` in CI |
| Infra and CI/CD (15) | Secure Secret Management | Secret Manager runtime injection + WIF + secret scanning | CI gitleaks/trufflehog check and Secret Manager adapter test |

## Five-day build plan

The build sequence aligns with a five-day sprint so each day ends with runnable, tested code.

1. **Day 1 (Scaffold, schemas, and Sheets adapter):** Initialize the standalone public GitHub repo using `agents-cli` conventions, define Pydantic schemas for wedding profile, vendor shortlists, and guests, build `SheetsAdapter` (Google Sheets API + local mock backend), and verify guided error recovery with offline unit tests.
2. **Day 2 (Multi-agent orchestration and Google Search):** Implement the Coordinator (`PLANNER_MODEL`), search-only Venue Finder (`AgentTool`), parallel Vendor Discovery `Workflow` (Photographer, Florist, DJ with `JoinNode` and merge), and Guest List sub-agent with tool confirmation and resumable sessions enabled. Verify all flows interactively in the ADK web UI.
3. **Day 3 (Context, memory, guardrails, and observability):** Wire `EventsCompactionConfig`, `VertexAiSessionService` / `VertexAiMemoryBankService` (with local SQLite fallbacks), async PII-scrubbed memory ingestion, `ModelArmorPlugin`, `ReflectAndRetryToolPlugin`, and `WeddingObservabilityPlugin` (structured JSON intent/outcome logs + PII scrubbing + OpenTelemetry).
4. **Day 4 (Automated evals, Terraform, and CI/CD):** Author the synthetic golden `.evalset.json` suite (`AgentEvaluator`), write Terraform modules for Agent Engine, Model Armor, DLP templates, Secret Manager, and WIF, and configure GitHub Actions CI/CD workflows. Verify `terraform validate` and full CI green on a pull request.
5. **Day 5 (Live GCP deployment, end-to-end verification, and demo):** Verify regional Gemini model IDs via `client.models.list()`, apply Terraform, deploy via `adk deploy agent_engine --otel_to_cloud`, run one live end-to-end synthetic wedding session, confirm Cloud Trace spans and PII-redacted Cloud Logs, scrub the README for public-repo hygiene, and record the optional demo video.

## Demo video outline

If you record the optional walkthrough video (target 3 minutes, English), follow a tight problem-to-proof flow using synthetic guest data only.

1. **Problem and architecture (0:00 to 0:45):** State the wedding coordination problem in two sentences and walk through Figure 1 (Coordinator, parallel Vendor Workflow, confirmed Sheets writes, and three-layer PII redaction).
2. **Live venue and parallel vendor search (0:45 to 1:35):** Show a sample planning prompt setting city, date, guest count, and budget, then display the live venue shortlist followed by parallel photographer, florist, and DJ results.
3. **Confirmed Google Sheet creation (1:35 to 2:20):** Add three synthetic guests (fake names, addresses, and 555 phone numbers), show the agent pausing for human approval, approve the change, and open the created Google Sheet showing the populated rows.
4. **Observability, PII redaction, and CI/CD proof (2:20 to 3:00):** Show the Cloud Trace span waterfall (illustrating parallel vendor execution), a structured JSON log proving intent and outcome capture with `[REDACTED_PHONE]` and `[REDACTED_ADDRESS]`, and a passing GitHub Actions run across unit tests, ADK evaluations, and Terraform validation.

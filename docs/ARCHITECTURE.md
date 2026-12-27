# Architecture

Contents: [big picture](#1-the-big-picture) · [agents](#2-the-agents) · [flow](#3-the-orchestrator) · [A2A](#4-how-agents-talk-a2a) ·
[human in the loop](#5-human-in-the-loop-authentication) · [database](#6-database) · [actions](#7-what-can-be-changed) ·
[confidence](#8-confidence-and-routing) · [security](#9-security-summary) · [tools](#10-tools-and-why) · [going to production](#11-before-production)

## 1. The big picture

```mermaid
flowchart TB
  E[Engineer] --> UI[Web page]
  A[Approver<br/>password + authenticator code] --> UI
  UI --> GW
  subgraph GW[Gateway :8000]
    API[FastAPI: login, incidents, approvals]
    ORC[LangGraph orchestrator]
    POL[Routing policy, plain code]
    API --> ORC --> POL
  end
  subgraph AG[Seven A2A agents]
    T[Triage :8101]
    K[Knowledge :8102]
    I[Impact :8103]
    D[Diagnosis :8104]
    R[Remediation :8105]
    V[Verification :8106]
    J[Evaluator :8107]
  end
  ORC -- "A2A + signed token" --> AG
  T & D & J & K --> LLM[OpenAI API<br/>Responses + Embeddings]
  subgraph DB[PostgreSQL or SQLite]
    OPS[(Users, incidents, approvals,<br/>audit, checkpoints)]
    KB[(Runbooks)]
    BILL[(Billing data)]
  end
  GW --> OPS
  K -- read --> KB
  I & V -- read --> BILL
  R -- "only writer" --> BILL
```

Eight separate processes. Each agent can be stopped, replaced or rewritten in another language as long as it keeps the same
Agent Card and message format.

## 2. The agents

| Agent | Input | What it does | Output | OpenAI? | Code |
|---|---|---|---|---|---|
| **Triage** | Ticket text | Picks 1 of 12 incident codes; extracts ids with regex; flags manipulative text | code, confidence, entities | Yes | `skills/triage.py` |
| **Knowledge** | Ticket, code | Ranks runbooks: 55% code match, 45% embedding similarity | top 3 runbooks | Embeddings | `skills/knowledge.py` |
| **Impact** | Code, entities | Read-only SQL: is the ticket's claim true, and how many CDRs and subscribers? | facts, true/false | No | `skills/impact.py` |
| **Diagnosis** | All of the above | Explains the cause, picks a runbook; code computes confidence | text, action, parameters | Yes | `skills/diagnosis.py` |
| **Remediation** | Action, parameters | Dry run first; executes only with a signed approval | plan, then result | No | `skills/remediation.py` |
| **Verification** | Action, parameters | Re-reads the database to confirm the fix | ok, detail | No | `skills/verification.py` |
| **Evaluator** | Ticket, answer, sources | Judge scores and RAG triad, before routing | 6 scores | Yes | `skills/evaluator.py` |

Impact, remediation and verification use no AI on purpose. Counting rows, running a fix and checking it have one right answer, so ordinary code is
safer, faster and testable.

## 3. The orchestrator

`billops/graph.py`, a LangGraph state machine:

```mermaid
flowchart LR
  S((Ticket)) --> T[triage]
  T --> K[knowledge]
  T --> I[impact]
  K --> D[diagnosis]
  I --> D
  D --> P[dry run]
  P --> E[evaluate]
  E --> R{policy}
  R -- auto --> X[execute]
  R -- approval --> H[/wait for human/]
  R -- escalate --> Z[engineer]
  H -- approved --> X
  H -- rejected --> Z
  X --> V[verify]
  V -- ok --> OK((resolved))
  V -- not ok --> Z
  Z -- "manual fix saved as runbook" --> KB[(knowledge base)]
```

- **Checkpoints.** State is saved after every step in the same database. A paused incident can wait for days, and a crashed one
  continues from its last step when the gateway restarts.
- **Pause.** `interrupt()` stops the graph at *wait for human*. Resuming proves nothing: the node reads the approvals table again,
  so calling resume without an approval just pauses again.
- **Parallel.** Knowledge and impact run at the same time.

## 4. How agents talk (A2A)

[A2A](https://a2a-protocol.org/) is an open protocol for agents to discover and call each other. This project uses the official
Python SDK (protocol 1.0, JSON-RPC over HTTP).

1. **Discovery.** Each agent publishes a card at `/.well-known/agent-card.json`: name, skills, address, required login.
2. **Message.** The gateway sends a message with one JSON data part. Pydantic models in `schemas.py` check it on both sides.
3. **Task.** The agent answers with a *task* that has a state and an artifact (the result).

| Task state | Meaning here |
|---|---|
| `COMPLETED` | Result attached |
| `AUTH_REQUIRED` | Remediation has a plan and needs a signed approval |
| `REJECTED` | Refused: precondition failed or input malformed |
| `FAILED` | Unexpected error; details stay in the agent's log |

The interesting part is remediation, where **one task spans the human pause**:

```mermaid
sequenceDiagram
  participant O as Orchestrator
  participant R as Remediation agent
  participant H as Approver
  O->>R: message: action + parameters
  R->>R: dry run, read-only
  R-->>O: task 86d1 AUTH_REQUIRED, plan + fingerprint
  O->>O: graph pauses, state saved
  H->>O: approve + authenticator code
  O->>O: check code, role, not own ticket
  O->>R: same task 86d1: plan + signed approval
  R->>R: check signature, repeat dry run, compare fingerprint
  R-->>O: COMPLETED, 26 rows changed
```

If the agent restarted meanwhile it no longer knows the task. The orchestrator then opens a new one with the same signed
plan. The database allows each plan to run once per incident, so a retry cannot apply it twice.

## 5. Human-in-the-loop authentication

| Layer | Rule | Where |
|---|---|---|
| Who are you? | Password, stored as an Argon2 hash | `security.check_password` |
| Is it really you, now? | A fresh 6-digit authenticator code for **every** decision; each code works once | `security.check_totp` |
| Guessing | 5 wrong tries lock the account for 15 minutes | `security._fail` |
| Are you allowed? | Only the `approver` role | `gateway.decide` |
| Separation of duties | You cannot approve an incident you created | `gateway.decide` |
| High risk | Two different approvers | `catalog.APPROVALS_BY_RISK` |
| Approval of *what*? | The fingerprint of action, parameters, row count and current data | `security.plan_hash` |
| Proof for the agent | Ed25519-signed token: 5 minutes, one incident, one plan, one use | `security.mint_approval_token` |
| Second check | The remediation agent applies the risk rules again and does not trust the gateway's routing | `remediation.execute` |

The gateway signs with a private key. Agents hold only the public key: they can check an approval but cannot create one.

## 6. Database

One schema (`billops/db.py`) works on PostgreSQL and SQLite.

```mermaid
erDiagram
  users ||--o{ approvals : gives
  incidents ||--o{ approvals : needs
  incidents ||--o{ a2a_calls : logs
  incidents ||--o{ audit_log : records
  incidents ||--o| executions : results_in
  incidents ||--o| review_queue : may_enter
  tariffs ||--o| pbf_map : mapped_by
  pbf_map_template ||--o{ tariffs : by_family
  tariffs ||--o{ rated_cdr_stage : rates
  billing_accounts ||--o{ plan_changes : has
  billing_accounts ||--o{ payments : receives
  billing_accounts ||--o{ credit_notes : receives
  billing_accounts ||--o{ account_discounts : has
  billing_accounts ||--o{ invoices : billed_by
  bill_runs ||--o{ invoices : produces
  tax_rates ||--o{ invoices : taxes
```

| Table | Holds |
|---|---|
| `users` | Password hash, role, authenticator secret, lockout |
| `incidents` | Ticket, status, code, confidence, plan and its fingerprint |
| `approvals` | Who decided what, on which fingerprint |
| `executions` | What ran, who authorised it, and the **values before the change** |
| `a2a_calls` | Every agent call: request, response, state, milliseconds |
| `audit_log` | Every event; each row contains the hash of the previous one, so edits are detectable |
| `runbooks` | Knowledge base: curated entries, and ones learned from engineers |
| `review_queue` | Answers for people to grade |
| `checkpoint*`, `writes` | LangGraph's saved state |
| `billing_accounts`, `plan_changes`, `payments`, `credit_notes`, `bill_runs`, `invoices`, `tax_rates`, `account_discounts` | **Simulated** account and invoice data |
| `pbf_map`, `pbf_map_template`, `tariffs`, `mediation_jobs`, `switch_files`, `rated_cdr_stage` | **Simulated** billing data |

## 7. What can be changed

`billops/catalog.py` (mediation and rating) and `billops/billing_updates.py` (billing updates) are the complete list. Nothing else can modify billing data.

| Incident | Action | Risk | Approvers |
|---|---|---|---|
| `PBF_MAP_NOT_FOUND` | Create the map from its template, re-queue the job | Low | 0 |
| `METAFILE_NOT_RECEIVED` | Ask the switch to resend, release the hold | Low | 0 |
| `DUPLICATE_CDR_SPIKE` | Quarantine extra copies (not deleted) | Medium | 1 |
| `TARIFF_RATE_MISMATCH` | Re-rate the batch to the current tariff | High | 2 |
| `BILL_RUN_STALLED` | Re-queue the bill run from its checkpoint | Low | 0 |
| `PLAN_CHANGE_NOT_APPLIED` | Move the account to the plan confirmed in the CRM | Medium | 1 |
| `PAYMENT_NOT_POSTED` | Post a settled payment to the balance | Medium | 1 |
| `CREDIT_NOTE_NOT_APPLIED` | Apply an issued credit note to the balance | Medium | 1 |
| `EXPIRED_DISCOUNT_ACTIVE` | End a discount on accounts past its end date | Medium | 1 |
| `TAX_RATE_OUTDATED` | Recalculate tax on **draft** invoices only | High | 2 |
| `ASN1_DECODE_ERROR`, `OTHER` | None: goes to an engineer | - | - |

What the billing-update actions refuse to do: post a failed payment, apply a draft credit note, apply a plan change the CRM
cancelled, or edit an invoice the customer already has. After a payment or credit note, verification recomputes the balance
from charges, payments and credits instead of trusting the stored figure.

To add one, write `preview`, `apply` and `verify` functions, register the `Action`, add a runbook that names it, and add golden cases.

## 8. Confidence and routing

`confidence = 0.45 x triage confidence + 0.55 x runbook score`, then limited by evidence:

| Finding | Limit |
|---|---|
| Billing data contradicts the ticket | 0.40 |
| An id is missing, or two were given | 0.50 |
| Runbook and triage disagree | 0.50 |
| Runbook has no automated action | 0.65 |

The model's own certainty is one input, never the decision. `policy.py` then routes. An otherwise automatic fix still goes
to a person if the text looks manipulative, the evaluator scores under 0.60, or OpenAI failed and rules were used instead.

## OpenAI integration

- **Typed answers.** Each call sends a JSON schema built from a Pydantic class. The reply is validated again in code.
- **Two models.** A different model grades the answers, so a model never marks its own work.
- **Privacy.** Calls set `store=False`, so replies are not kept as stored responses. OpenAI's own data terms still apply.
- **Failure.** The SDK retries rate limits and network errors twice. After that the agent uses built-in rules, marks the result
  `offline-fallback`, and policy requires a person.
- **Key.** Read from `.env` or the environment by the agents. It is never logged, stored in the database or shown in the page.

## 9. Security summary

- **Prompt injection:** ticket text is marked as data; identifiers come from regex; the model's runbook id must be one that was retrieved.
- **SQL injection:** parameters must match strict patterns, and every statement is parameterised.
- **Stolen or replayed tokens:** short life, single audience, single use.
- **Fake agent card:** the gateway refuses a card that points to another address, so tokens cannot be redirected.
- **Changed data:** execution runs in a serialisable transaction and repeats the dry run; a different result voids the approval.
- **Browser:** HttpOnly SameSite cookie, required custom header, content security policy, text-only rendering.
- **Database (PostgreSQL):** `deploy/postgres-roles.sql` gives six agents read-only access and remediation only the columns it needs.
- **Not covered:** the audit chain shows edits, but someone with full database access could rebuild all of it. Ship it to
  write-once storage if that matters.

## 10. Tools, and why

| Tool | Used for | Why this one |
|---|---|---|
| **A2A SDK** (`a2a-sdk`) | Agent-to-agent calls | Open standard; its `AUTH_REQUIRED` state fits human approval exactly |
| **LangGraph** | Orchestration | Durable checkpoints and `interrupt()` for human pauses |
| **FastAPI + Uvicorn** | Gateway and agent servers | Typed validation, async, simple to deploy |
| **PostgreSQL / SQLite** | All data | PostgreSQL for real use; SQLite so it runs with no setup |
| **SQLAlchemy** | Database access | One schema for both, parameterised by default |
| **Pydantic** | Message contracts | Rejects malformed agent or LLM output |
| **OpenAI API** (`openai`) | Triage, diagnosis, judge, runbook search | Responses API with strict structured outputs, plus embeddings; all calls are in `llm.py` |
| **PyJWT + cryptography** | Signed tokens | Ed25519: agents can verify but not sign |
| **Argon2, PyOTP** | Passwords, authenticator codes | Argon2 resists cracking; TOTP works with any authenticator app |
| **pytest, PyYAML** | Tests, gate limits | Standard |
| **GitHub Actions** | CI gate | Lives with the code |
| **Docker Compose** | Optional packaging | One command for all services |

The web page is one HTML file with no framework or build step.

**Not used, on purpose:** OpenSearch or a vector database (twelve runbooks fit in memory; move the vectors there when there
are hundreds), and LangChain (one small adapter was enough).

## 11. Before production

1. Replace the simulated billing tables and the switch step in `catalog.py` with your real systems, starting read-only.
2. Use company single sign-on instead of the demo users, and set `BILLOPS_ENV=prod`.
3. Put HTTPS in front, set `COOKIE_SECURE=true`, and encrypt traffic between agents.
4. Keep the private key and authenticator secrets in a vault. Today they are a local file and a database column.
5. Run **one** gateway: the audit chain and incident locks live in its process. Agents can be scaled, but keep remediation at one.
6. Undo is not automatic. `executions.before_image` keeps the old values so an engineer can restore them.
7. Rebuild the golden set from real tickets, and check your data rules before sending ticket text to an LLM.

# BillOps: multi-agent billing incident resolution

Telecom billing incidents come in as tickets or log lines. Seven AI agents, talking over the
**A2A (Agent2Agent) protocol**, classify the incident, look up runbooks, check the billing database,
propose a fix and grade the answer. Safe fixes run on their own. Anything that touches customer
charges waits for a **person who proves who they are** with a password and an authenticator code.

| Document | What is in it |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Diagrams, every component, database tables, security design, tools and why each was chosen |
| [docs/WALKTHROUGH.md](docs/WALKTHROUGH.md) | Run it step by step and see what happens inside at each step |
| [docs/EVALUATION.md](docs/EVALUATION.md) | The 8 evaluation checks: where each lives, current results, known gaps |

`index.html` is the earlier interactive demo of the idea. This project is the working backend.

## High-level notes

- **The LLM explains and chooses; it never writes SQL or decides to run anything.** It picks a runbook.
  Code maps that to one of ten pre-written, parameterised actions.
- **Routing is plain code.** Confidence 0.85 or more and low risk: automatic. 0.70 to 0.85, or any
  medium or high risk: a person. Below 0.70: an engineer takes over.
- **An approval covers one exact plan.** If the data changes before it runs, the approval is void.
- **The AI runs on the OpenAI API.** It needs your key. Without one it stops with a clear message; it never quietly uses rules.
  `LLM_PROVIDER=offline` runs the whole system on built-in rules for demos and CI.
- **Billing data and the switch are simulated.** No real customer data is included.

## Incidents it handles

| Area | Incident types |
|---|---|
| Mediation and rating | Missing PBF map, missing metafile, duplicate CDRs, wrong tariff rate, ASN.1 decode error |
| Billing updates | Plan change not applied, payment not posted, credit note not applied, stalled bill run, outdated tax rate, expired discount |

Upgrading from an earlier copy? Run `python -m billops init` once to add the new tables. It also resets the sample billing data.

## Quick start (Windows, PowerShell)

```powershell
git clone https://github.com/ravimshetty/billops-agent.git
cd billops-agent
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

copy .env.example .env
notepad .env                # paste your key after OPENAI_API_KEY= and save

python -m billops check-openai   # tests the key and all three models
python -m billops init      # tables, demo users, sample billing data
python -m billops up        # 7 agents + gateway
```

Open <http://127.0.0.1:8000>. Logins are in `.secrets\demo_users.txt`.
On macOS or Linux use `source .venv/bin/activate`; everything else is the same.

**First thing to try**

1. Log in as `asha` (engineer), open **New incident**, choose *Duplicate CDR spike*, submit.
2. Log out, log in as `vikram` (approver), open the incident, read the proposed change.
3. In a second terminal (with the venv active) run `python -m billops totp vikram`, enter the code, press **Approve and run**.
   (For real use, add the setup key from `demo_users.txt` to Google or Microsoft Authenticator.)

## Use your PostgreSQL (port 5433)

Create the database once, as the `postgres` user:

```sql
CREATE ROLE billops LOGIN PASSWORD 'choose-one';
CREATE DATABASE billops OWNER billops;
```

In `.env`, set the line below, then run `init` and `up` again.

```
DATABASE_URL=postgresql+psycopg://billops:choose-one@localhost:5433/billops
```

For separate read-only and fix-only agent logins, see `deploy/postgres-roles.sql`.

## OpenAI settings

| Used for | API | Default model | Setting |
|---|---|---|---|
| Triage, diagnosis | Responses, structured output | `gpt-6-luna` | `OPENAI_MODEL` |
| Evaluator (judge) | Responses, structured output | `gpt-6.1-terra` | `OPENAI_JUDGE_MODEL` |
| Runbook search | Embeddings | `text-embedding-3-small` | `OPENAI_EMBEDDING_MODEL` |

One incident makes 3 Responses calls and 1 embedding call. Tokens per call are shown under **Agent calls** in the web page.
Prices change, so check <https://developers.openai.com/api/docs/pricing>, and set a monthly budget on your OpenAI project.
Ticket text and database facts are sent to OpenAI, so do not submit real customer data unless your company allows it.

To measure quality with OpenAI: `python -m evals.run --sample 10` for a quick look, then `python -m evals.run` for the full set
(several hundred calls).

## Commands

| Command | Does |
|---|---|
| `python -m billops init` | Create tables, demo users; reset the sample billing data |
| `python -m billops init --reset-users` | Same, with new passwords and authenticator keys |
| `python -m billops check-openai` | Test the OpenAI key, credit and model access |
| `python -m billops up` | Start everything; Ctrl+C stops it |
| `python -m billops agent triage` | Start one agent (also `gateway`) |
| `python -m billops totp vikram` | Print a demo code (development only) |
| `python -m billops audit` | Check that the audit log was not altered |
| `python -m billops export-reviews FILE` | Turn human review labels into judge test cases |
| `python -m pytest -q` | All tests |
| `python -m evals.run --gate` | All 8 checks; exit code 1 if a limit is crossed |

## Docker

Set `POSTGRES_PASSWORD` and `OPENAI_API_KEY` in `.env`, then `docker compose up --build`. Logins:
`docker compose exec gateway cat /keys/private/demo_users.txt`.

## If something goes wrong

| Symptom | Fix |
|---|---|
| `address already in use` | Another process has port 8000 or 8101 to 8107. Stop the other `up`, or set `GATEWAY_PORT` |
| `check-openai` says FAILED | The line under it gives the reason: wrong key, no credit, or no access to that model. Change the model in `.env` if needed |
| Every incident waits for a person, engine `offline-fallback` | OpenAI calls are failing. Run `check-openai` |
| "authenticator code already used" | Each code works once. Wait for the next one |
| "account locked" | Five wrong tries lock the account for 15 minutes. For the demo: `init --reset-users` |
| Codes are always wrong | The computer and phone clocks differ. Turn on automatic time |
| "you cannot approve an incident you created" | Intended. Approve as a different approver |
| A sample incident now escalates | It is already fixed, so the ticket no longer matches the data. Run `init` to reset |
| Incident shows `failed` | An agent was down. Start it and press **Retry from last checkpoint** |
| Open it from a phone | Set `GATEWAY_HOST=0.0.0.0`, use the laptop's IP. Plain HTTP exposes passwords on that network, so put HTTPS or a VPN in front for anything but a demo |

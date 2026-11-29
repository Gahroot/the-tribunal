# Enterprise demo-led acquisition

Package: `app/services/revenue_engine/enterprise/`. Per-workspace settings live under
`workspace.settings["enterprise_acquisition"]` (`settings.py`, off by default).

## Demo commissions and the EZ Coder integration contract

A demo commission is one durable build job for one account (`demo_commissions`). The
idempotency key is unique per workspace, so creating a commission again returns the
existing row. Demos are built in **EZ Coder goal mode**, which runs the EZ Goals
coordinator and its workers headless over ACP. A plain prompt is not used.

### Inputs (rendered by `brief.py` when the commission is created, stored in `brief`)

| Input | Where | Contract |
|---|---|---|
| GOAL | `commission.goal`, `<commission dir>/GOAL.txt`, `goal.json.goal` | One outcome-focused goal of at most 2000 chars. It says what the target buyers and users want, built from the use case's dream outcome and the personas' desired outcomes. |
| PRD | `<commission dir>/PRD.md`, attached as file context | Sections: 1 business goal, 2 public evidence (claim, source, retrieved, kind), 3 personas and desired outcomes, 4 deliverables with completion checks (including the trust layer), 5 experience bar with Refero references, 6 technical constraints, 7 repo deliverables, 8 unknowns, 9 acceptance criteria, 10 out of scope. Web-sourced text is scrubbed for prompt injection. |
| Standing instructions | `goal.json.instructions` (at most 4000 chars) | Build a steroids corpus directory first. Base UX on 2-4 apps studied through the Refero MCP. AI runs through the Codex/ChatGPT subscription (bring your own model) with a labelled offline fallback. Synthetic data and the independent-demo disclosure. No deploy, email, global installs, logins or commits. Fix `REMEDIATION.md` first if it exists. Write `DONE.md` in the goal folder once everything is verified. |
| Context files | copied into the commission dir | `settings.context_files`. The default is the playbook's `DEMO_QUALITY_BAR.md` and `DOMAIN_KIT_PRIVATE_CREDIT_CRE.md`. Read-only reference folders (`reference_folders`) are attached only when they exist. |
| V2 goal | `brief.v2_goal`, `GOAL-v2.txt` | Asks "what's the next big goal to refine this based on what exists?" and covers numbers, spacing, padding, animation, scannability and gaps. It runs on the same repo. |

### Layout

```
<build_root>/<commission_id>/           # default ~/.tribunal/demo-builds
  PRD.md GOAL.txt GOAL-v2.txt DEMO_QUALITY_BAR.md DOMAIN_KIT_*.md
  repo/                                 # the demo; commission.build_dir; deployed later
  runner-v1.log runner-v2.log
<goals_root>/demo-<slug>/               # default ~/.ezcoder/goals; slug <= 12 chars
  goal.json  .tribunal-commission  pid  exit_code  DONE.md  logs/acp-run.jsonl
<goals_root>/demo-<slug>-v2/            # refinement phase (name <= 15 chars)
```

`goal.json` contains `schemaVersion: 1`, `id`, `name`, `goal`, `context[{path,kind}]`,
`createdAt` and `instructions`. `startedAt` is set too, so the goal starts active and
shows no start card. The shape is checked by `executor.validate_goal_record`. Each goal
folder is claimed atomically and tagged with `.tribunal-commission` (`<id>:<phase>`). A
commission phase therefore never gets a second goal folder: the recorded path, or an
owned folder found by its tag, is reused.

### Execution (`executor.EzcoderGoalExecutor`)

Each phase runs `node scripts/ezcoder/ez-goal-run.mjs <goalDir> <maxRounds>`. The script
is a vendored copy of the acquire-clients runner. It runs detached in its own process
group with a minimal environment (no database URL, keys or provider secrets). A `sh`
wrapper writes `exit_code`. Polling reads only the `pid` and `exit_code` files, so a
build carries on correctly after an API or worker restart. The pid only counts as alive
when its command line carries `commission=<id>:<phase>`. Otherwise the build is reported
as `lost` and is retried within `max_attempts`.

- **Phase complete:** `DONE.md` exists in the phase's goal folder and the runner exited
  with code 0. The path is stored in `artifacts.done_md[phase]`. If the runner exits 0
  without `DONE.md` (it hit the maximum number of rounds), the phase has failed.
- **Phases:** v1 completes, then v2 starts automatically on the same repo
  (`artifacts.phase`). When v2 completes, the commission moves to `verifying`.
- **Retries:** a retry resumes at the first unfinished phase. If both phases finished but
  verification failed, v2 runs again: the old `DONE.md` is archived as
  `DONE.attempt-N.md` and the failures are written to `repo/REMEDIATION.md`.
- **Timeout:** `build_timeout_minutes` (default 720) covers both phases and ends with
  SIGKILL to the process group. Cancel sends SIGTERM to the process group.
- `FakeExecutor` is used in tests and supports `phases=("v1", "v2")`.

### Outputs

The outputs are `DONE.md` for each phase (what was built, how to run it, verification
evidence, quality-bar gate results, known gaps), plus `repo/` with its README, docs and
`evidence/` folder (screenshots, usability.md, performance.md, test results).

### States (`commissions.TRANSITIONS`)

```
queued      -> building | cancelled
building    -> verifying | remediation | rejected | cancelled   (covers both phases)
verifying   -> verified | remediation | rejected | cancelled
remediation -> building | rejected | cancelled
verified    -> deployed | cancelled
deployed    -> expired | revoked
rejected, expired, revoked, cancelled: terminal
```

- `verified` and `deployed` require every independent gate item (`verification.py`) to
  pass for the current attempt. The builder's own `DONE.md` does not count as
  verification.
- Before a build launches, these are checked: the global, workspace and account kill
  switches (which also cancel a running build), pause, exclusions, attempts, the
  per-commission, per-account and monthly budgets, and the global, workspace and account
  concurrency caps.
- Deployment (`deploy.py`, Vercel adapter) is a separate operator or opt-in step
  (`auto_deploy_verified`). Expiry and revocation remove the deployment.

### Worker

`app/workers/enterprise_commission_worker.py` is gated by
`enterprise_acquisition_worker_enabled` and polls every
`enterprise_acquisition_poll_interval` seconds. It advances open commissions for each
workspace, then commits.

## Kit-backed pilot and launch checklist

- **No scratch builds.** A fresh commission records the selected kit, version,
  dependency-closed module list, brand, and unique work. Missing kit blocks the
  real executor. Start with a new idempotency key when superseding an old brief;
  keep the old record, cancel it, and do not repurpose its build folder.
- **Brand and data.** Use the prospect’s palette and name in text, not its logo;
  use our own product name, synthetic data/personas, and the exact independent
  concept disclosure. Only use sourced prospect facts; do not import CRM
  contact details into the demo or put them in a deployed bundle.
- **Harvest is staged, not promoted.** After a checked build, the worker lists
  added module IDs under `artifacts.harvest` when enabled. It never copies or
  overwrites the shared kit. `goal_max_rounds_harvest` and
  `harvest_timeout_minutes` are review limits recorded with the proposal, not
  an automatic promotion job. In a separate candidate checkout remove prospect
  assets, data, names and secrets; prove the original kit still works and pass
  the suites with the candidate enabled and disabled before versioning it.
- **Economics.** Commission detail has `metrics`; the `funnel` has
  `demo_economics` with per-kit and monthly rollups. Kit reuse is the share of
  commissions based on kits. Build spend includes failed attempts and may use
  estimates; it is not accounting cash expenditure. Track held separately
  from booked and collected separately from signed. Test sends aren't counted
  as sales outreach in the funnel.
- **Hosting.** Operator deploy only until a hosted rehearsal passes. A kit with
  a Railway configuration uses Railway unless the manifest explicitly selects
  a provider. Confirm usage budget before provisioning. Use a new isolated
  demo project, secret-store passcode and signing key, offline AI, no external
  mail or real-data imports, no reseed token, and no production CRM database.
  Plan disposable synthetic state or a mount with a demonstrated restore.
- **Post-deploy.** An independent operator must test anonymous pages, APIs and
  downloads, wrong and correct passcode, the golden path on mobile and desktop,
  noindex/robots, and rotation or takedown. Record the evidence reference with
  `POST /commissions/{id}/verify-hosted`. The endpoint also probes the same
  hosted URL anonymously. It does not substitute for the browser check or take
  the passcode. Don't share a link before both checks pass.
- **Outreach.** Keep `outreach_live=false` and the allowlist limited to the
  approved test mailbox. Verify a current, published work email before linking
  it to a prospect; don't send to inferred addresses. Each real first touch
  needs explicit approval for the exact draft, recipient and sender. Changed
  recipient/sender/address/link/test status requires a fresh draft. Confirm
  the valid mailing address for the sending entity, authenticated sending
  domain, reply and unsubscribe round trips, signed webhooks, bounce handling,
  and double-send prevention. Test booking and cancellation before approving
  a real first touch. See the [FTC commercial email guide](https://www.ftc.gov/business-guidance/resources/can-spam-act-compliance-guide-business).
- **Recovery and scale.** Rehearse on a restored copy before a production
  migration. Verify provider backups and time an isolated restore that also
  recovers build artifacts. Use one build worker, keep automated deploys off,
  and reconcile provider project IDs and confirmed takedown until claiming and
  provider operations are durable. No code-only review establishes recovery.

Local contact staging (dry-run unless `--apply`; local `black-mountain-pilot`
only; add missing names with a source, never import email addresses):

```sh
uv run python -m scripts.ops.import_enterprise_pilot_contacts /path/to/contacts.json
```

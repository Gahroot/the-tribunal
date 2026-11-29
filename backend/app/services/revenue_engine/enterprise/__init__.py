"""Enterprise demo-led acquisition (sub-package of the revenue engine).

Black Mountain's internal engine for $50k+ implementation contracts: discover
institutional finance firms from free public data (SEC EDGAR / IAPD), build a
sourced dossier, qualify on risk-adjusted contribution, commission an EZCODER
demo build, gate it behind independent verification + a clean-session URL
check, then draft approval-gated outreach through the existing revenue-engine
``PendingAction`` flow. See ``backend/docs/enterprise-acquisition.md``.

Modules:

* ``settings``      — per-workspace knobs under ``workspace.settings["enterprise_acquisition"]``
* ``normalize``     — name/domain normalisation + dedupe keys
* ``sec_client``    — rate-limited EDGAR full-text search, submissions, Form D, IAPD
* ``untrusted``     — bounded website fetch + prompt-injection scrubbing
* ``discovery``     — dedupe/upsert accounts, exclusions
* ``ai``            — structured AI calls with deterministic fallbacks
* ``dossier``       — evidence + dossier (fact / assumption / hypothesis)
* ``use_cases``     — opportunity candidates + value-equation selection
* ``qualification`` — 9-dimension scorecard -> expected contribution
* ``brief``         — EZCODER goal + account brief rendering
* ``executor``      — build executor interface (subprocess ezcoder / fake)
* ``commissions``   — durable commission state machine + job advancement
* ``deploy``        — Vercel adapter (fake in tests) + clean-session URL check
* ``outreach``      — demo email drafts + send guards; ``outreach_handlers`` executes
* ``funnel``        — stage counts, cost and elapsed time from the event ledger
* ``replies``       — ``+ea-<stakeholder>`` reply routing, reply stop, escalation
* ``stakeholders``  — operator-entered stakeholder email -> deduped LeadProspect
"""

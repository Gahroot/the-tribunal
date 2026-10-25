"""Apollo-backed autonomous revenue engine.

Stages (each a thin layer over existing Tribunal primitives):

1. Prospecting  — ``prospecting.py``: Apollo people search -> dedupe -> enrich ->
   ICP fit score -> ``LeadProspect`` (source_type ``apollo``).
2. Research     — ``research.py``: buying signals + AI research brief.
3. Outreach     — ``outreach.py``: personalized multistep email sequences on
   ``OutboundSequence``/``Enrollment``, approval-gated, compliance-checked.
4. Qualification— ``replies.py``: inbound reply classification, answers,
   qualification, meeting booking via Cal.com.
5. Deals        — ``deals.py``: stall detection, proposals, next actions
   (reuses ``DealCoachService``).
6. Optimization — ``metrics.py`` / ``optimizer.py``: funnel metrics from
   ``RevenueEngineEvent`` and ICP/sequence tuning.

Shared primitives: ``config.py`` (workspace engine settings + approval policy),
``events.py`` (funnel ledger), ``suppression.py`` (email do-not-contact),
``apollo_client.py`` (per-workspace Apollo API client), ``icp.py`` (presets +
fit scoring).
"""

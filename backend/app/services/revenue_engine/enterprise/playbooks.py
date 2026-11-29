"""Segment playbooks: industry assumptions, pains and demo use-case templates.

Everything here is an *industry assumption* (generic to the segment, not a
claim about a specific firm). Numbers are deliberately conservative ranges and
are shown to operators/prospects as assumptions to validate in discovery.
"""

from __future__ import annotations

from typing import Any

LOADED_HOURLY_RATE = (120.0, 220.0)  # USD, investment-professional loaded cost

SEGMENT_CONTEXT: dict[str, dict[str, Any]] = {
    "private_credit": {
        "business_model": "Raises capital from LPs and earns management/incentive fees by "
        "originating and managing private loans.",
        "revenue_drivers": ["Deployed capital (fee base)", "Net interest margin", "Loss avoidance"],
        "workflows": [
            "Deal intake and screening",
            "Underwriting and credit memo preparation",
            "Investment committee packaging",
            "Covenant / borrowing-base monitoring",
            "LP reporting",
        ],
        "constraints": [
            "SEC adviser regulation",
            "LP confidentiality",
            "Audit trail for IC decisions",
        ],
    },
    "cre": {
        "business_model": "Acquires, finances or lends against commercial real estate; earns "
        "fees, spread and promote on property-level performance.",
        "revenue_drivers": ["Loan/asset volume", "Spread / yield", "Asset-level NOI"],
        "workflows": [
            "Broker package / OM intake",
            "Rent roll and operating statement normalisation",
            "Loan sizing (LTV / DSCR / debt yield)",
            "IC memo and term sheet",
            "Asset management and draw monitoring",
        ],
        "constraints": ["Property data arrives as PDFs/Excel", "Lender/LP reporting obligations"],
    },
    "private_equity": {
        "business_model": "Raises funds to acquire companies; earns fees and carry on exits.",
        "revenue_drivers": ["Fund size (fee base)", "Portfolio value creation", "Exit multiples"],
        "workflows": [
            "Deal sourcing and screening",
            "Diligence data rooms",
            "Portfolio KPI collection",
            "Quarterly LP reporting",
        ],
        "constraints": ["Portfolio company data heterogeneity", "LP confidentiality"],
    },
    "lender": {
        "business_model": "Originates and services loans; earns interest and fees.",
        "revenue_drivers": ["Origination volume", "Net interest margin", "Credit losses"],
        "workflows": [
            "Application intake",
            "Document collection and spreading",
            "Credit decisioning",
            "Servicing and exception handling",
        ],
        "constraints": ["Fair-lending and consumer-protection rules", "Examiner audit trail"],
    },
}
SEGMENT_CONTEXT["investment_manager"] = SEGMENT_CONTEXT["private_credit"]
SEGMENT_CONTEXT["other"] = SEGMENT_CONTEXT["private_credit"]


def _assumption(name: str, low: float, high: float, unit: str) -> dict[str, Any]:
    return {
        "name": name,
        "low": low,
        "high": high,
        "unit": unit,
        "kind": "industry_assumption",
        "source": "Black Mountain segment playbook (to validate in discovery)",
    }


# Each template: hours saved/week per user x users x loaded rate x 48 weeks.
USE_CASE_TEMPLATES: list[dict[str, Any]] = [
    {
        "key": "credit_screening_ic_memo",
        "segments": ("private_credit", "cre", "lender", "investment_manager"),
        "keywords": ("credit", "loan", "lend", "bridge", "mezz", "note", "underwrit", "debt"),
        "title": "Deal screening -> deterministic sizing -> IC memo",
        "problem": "Analysts re-key broker packages into spreadsheets and hand-assemble IC memos, "
        "so a small team screens fewer deals than it could.",
        "workflows": [
            "Upload a deal package and extract key terms",
            "Screen against an illustrative credit box",
            "Size the loan with transparent, editable assumptions",
            "Generate an IC memo with traceable sources",
        ],
        "personas": ["Credit analyst (daily user)", "Head of credit (approver)"],
        "hours_per_user_week": (3.0, 8.0),
        "users": (2, 6),
        "feasibility": 0.85,
        "dream_outcome": 8,
        "time_weeks": 5,
        "effort": 3,
    },
    {
        "key": "portfolio_monitoring",
        "segments": ("private_credit", "lender", "cre", "investment_manager"),
        "keywords": (
            "portfolio",
            "monitor",
            "covenant",
            "borrowing base",
            "servic",
            "asset management",
        ),
        "title": "Portfolio / covenant monitoring with exception alerts",
        "problem": "Borrower reports arrive in inconsistent formats; covenant checks and "
        "watch-list updates are manual and late.",
        "workflows": [
            "Ingest borrower compliance packages",
            "Compute covenant tests and trend them",
            "Flag exceptions and draft borrower follow-ups",
        ],
        "personas": ["Portfolio manager", "Operations analyst"],
        "hours_per_user_week": (2.0, 6.0),
        "users": (2, 5),
        "feasibility": 0.75,
        "dream_outcome": 7,
        "time_weeks": 6,
        "effort": 4,
    },
    {
        "key": "lp_reporting",
        "segments": ("private_credit", "private_equity", "cre", "investment_manager"),
        "keywords": ("investor", "lp", "fund", "raise", "reporting", "capital"),
        "title": "Quarterly LP reporting pack automation",
        "problem": "Quarterly LP letters and data requests are assembled by hand from "
        "multiple spreadsheets, consuming senior time at quarter end.",
        "workflows": [
            "Pull fund and position data into one model",
            "Generate the quarterly pack with commentary drafts",
            "Answer LP data requests from the same source",
        ],
        "personas": ["CFO / IR lead", "Fund accountant"],
        "hours_per_user_week": (1.0, 4.0),
        "users": (2, 4),
        "feasibility": 0.7,
        "dream_outcome": 6,
        "time_weeks": 6,
        "effort": 4,
    },
    {
        "key": "diligence_workspace",
        "segments": ("private_equity", "investment_manager", "other"),
        "keywords": ("diligence", "acquisition", "buyout", "deal"),
        "title": "Diligence workspace with sourced findings",
        "problem": "Diligence findings live in email and data-room notes, slowing IC prep.",
        "workflows": [
            "Organise data-room documents by workstream",
            "Extract findings with source citations",
            "Produce an IC-ready diligence summary",
        ],
        "personas": ["Deal associate", "Deal partner"],
        "hours_per_user_week": (2.0, 6.0),
        "users": (2, 6),
        "feasibility": 0.7,
        "dream_outcome": 7,
        "time_weeks": 6,
        "effort": 4,
    },
]


def template_assumptions(tpl: dict[str, Any]) -> list[dict[str, Any]]:
    h, u = tpl["hours_per_user_week"], tpl["users"]
    return [
        _assumption("Hours saved per user per week", h[0], h[1], "hours"),
        _assumption("Users of the workflow", u[0], u[1], "people"),
        _assumption("Loaded hourly cost", LOADED_HOURLY_RATE[0], LOADED_HOURLY_RATE[1], "USD/hour"),
        _assumption("Working weeks per year", 48, 48, "weeks"),
    ]


def template_value_range(tpl: dict[str, Any]) -> tuple[float, float]:
    h, u = tpl["hours_per_user_week"], tpl["users"]
    low = h[0] * u[0] * LOADED_HOURLY_RATE[0] * 48
    high = h[1] * u[1] * LOADED_HOURLY_RATE[1] * 48
    return round(low, -2), round(high, -2)

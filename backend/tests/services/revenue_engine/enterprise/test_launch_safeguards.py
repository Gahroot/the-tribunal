"""Launch checks for staged module reuse, post-deploy exposure, and send approvals."""

import httpx
import pytest

from app.services.revenue_engine.enterprise.harvest import stage_harvest
from app.services.revenue_engine.enterprise.outreach import postal_address_configured
from app.services.revenue_engine.enterprise.settings import EnterpriseAcquisitionSettings
from app.services.revenue_engine.enterprise.verification import GATE_ITEMS, check_url, record_check
from tests.services.revenue_engine.enterprise.test_executor import _commission


def test_placeholder_is_not_a_postal_address() -> None:
    assert not postal_address_configured(None)
    assert not postal_address_configured("[add mailing address]")
    assert not postal_address_configured("TBD")
    assert postal_address_configured("1 Main St, Denver, CO 80202")


def test_harvest_only_stages_measured_modules_after_independent_checks() -> None:
    commission = _commission()
    commission.state = "verified"
    commission.brief = {"composition": {"kit_module_ids": ["core"]}}
    commission.artifacts = {
        "kit": {"kit_id": "credit-platform", "kit_version": "kit-v1"},
        "metrics": {"new_modules": ["review-queue", "review-queue", "core", "../bad"]},
    }
    cfg = EnterpriseAcquisitionSettings()
    stage_harvest(commission, cfg)
    assert "harvest" not in commission.artifacts
    for category, entries in GATE_ITEMS.items():
        for item in entries:
            record_check(
                commission,
                category=category,
                item=item,
                passed=True,
                verifier="qa",
                artifacts=["evidence/test.md"],
            )
    stage_harvest(commission, cfg.model_copy(update={"harvest_enabled": False}))
    assert "harvest" not in commission.artifacts
    stage_harvest(commission, cfg)
    assert commission.artifacts["harvest"]["module_candidates"] == ["review-queue"]
    assert commission.artifacts["harvest"]["status"] == "awaiting_review"
    initial = commission.artifacts
    stage_harvest(commission, cfg)
    assert commission.artifacts is initial


@pytest.mark.parametrize("real_wall", [False, True])
async def test_hosted_probe_distinguishes_password_wall_from_copy(real_wall: bool) -> None:
    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        if real_wall and request.url.path == "/":
            return httpx.Response(307, headers={"location": "/passcode"})
        return httpx.Response(
            200,
            headers={"x-robots-tag": "noindex"},
            text='<input type="password">' if real_wall else "The app mentions a passcode.",
        )

    result = await check_url("https://pilot.example", transport=httpx.MockTransport(transport))
    assert result.passed is real_wall

"""Revenue engine API package (mounted at /workspaces/{workspace_id}/revenue-engine)."""

from fastapi import APIRouter

from app.api.v1.revenue_engine import core, deals, enterprise, metrics, outreach, replies

router = APIRouter()
router.include_router(core.router)
router.include_router(outreach.router)
router.include_router(replies.router)
router.include_router(deals.router)
router.include_router(metrics.router)
router.include_router(enterprise.router)

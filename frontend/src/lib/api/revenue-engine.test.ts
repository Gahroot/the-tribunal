import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
}));

import { apiGet, apiPost } from "@/lib/api";

import { cleanParams, revenueEngineApi } from "./revenue-engine";

const BASE = "/api/v1/workspaces/ws-1/revenue-engine";

describe("revenueEngineApi", () => {
  beforeEach(() => vi.clearAllMocks());

  it("drops empty prospect filters", async () => {
    vi.mocked(apiGet).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
    await revenueEngineApi.listProspects("ws-1", { status: "", q: "acme", min_fit: 60, page: 1 });
    expect(apiGet).toHaveBeenCalledWith(`${BASE}/prospects`, {
      params: { q: "acme", min_fit: 60, page: 1 },
    });
  });

  it("requests metrics for a window and optional ICP", async () => {
    vi.mocked(apiGet).mockResolvedValue({});
    await revenueEngineApi.getMetrics("ws-1", 7);
    expect(apiGet).toHaveBeenCalledWith(`${BASE}/metrics`, { params: { days: 7 } });
  });

  it("creates an ICP from the fund-manager preset without empty fields", async () => {
    vi.mocked(apiPost).mockResolvedValue({});
    await revenueEngineApi.createIcpFromPreset("ws-1", {
      preset: "investment_fund_managers",
      value_proposition: undefined,
    });
    expect(apiPost).toHaveBeenCalledWith(`${BASE}/icps/from-preset`, {
      preset: "investment_fund_managers",
    });
  });

  it("posts deal actions to the contract paths", async () => {
    vi.mocked(apiPost).mockResolvedValue({});
    await revenueEngineApi.draftProposal("ws-1", "opp-1");
    await revenueEngineApi.recomputeNextAction("ws-1", "opp-1");
    expect(apiPost).toHaveBeenNthCalledWith(1, `${BASE}/deals/opp-1/proposal`);
    expect(apiPost).toHaveBeenNthCalledWith(2, `${BASE}/deals/opp-1/next-action`);
  });

  it("cleanParams keeps zero and false", () => {
    expect(cleanParams({ a: 0, b: false, c: null, d: "" })).toEqual({ a: 0, b: false });
  });
});

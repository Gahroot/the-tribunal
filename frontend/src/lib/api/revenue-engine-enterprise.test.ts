import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPatch: vi.fn(),
}));

import { apiGet, apiPatch, apiPost } from "@/lib/api";
import { queryKeys } from "@/lib/query-keys";

import { enterpriseApi, parseImportPayload } from "./revenue-engine-enterprise";

const BASE = "/api/v1/workspaces/ws-1/revenue-engine/enterprise";

describe("enterpriseApi", () => {
  beforeEach(() => vi.clearAllMocks());

  it("lists accounts without empty filters but keeps excluded=false", async () => {
    vi.mocked(apiGet).mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
    await enterpriseApi.listAccounts("ws-1", {
      q: "",
      segment: null,
      status: "qualified",
      excluded: false,
      page: 2,
    });
    expect(apiGet).toHaveBeenCalledWith(`${BASE}/accounts`, {
      params: { status: "qualified", excluded: false, page: 2 },
    });
  });

  it("maps account and commission actions to the contract paths", async () => {
    vi.mocked(apiPost).mockResolvedValue({});
    vi.mocked(apiPatch).mockResolvedValue({});
    await enterpriseApi.research("ws-1", "a1");
    await enterpriseApi.selectUseCase("ws-1", "a1", "uc1");
    await enterpriseApi.selectUseCase("ws-1", "a1");
    await enterpriseApi.createCommission("ws-1", "a1", null);
    await enterpriseApi.cancelCommission("ws-1", "c1", "wrong use case");
    await enterpriseApi.deployCommission("ws-1", "c1");
    await enterpriseApi.revokeCommission("ws-1", "c1", "prospect asked");
    await enterpriseApi.overrideQualification("ws-1", "a1", {
      decision: "qualified",
      reason: "Partner intro",
    });
    await enterpriseApi.updateAccount("ws-1", "a1", { paused: true });

    expect(vi.mocked(apiPost).mock.calls).toEqual([
      [`${BASE}/accounts/a1/research`, { use_ai: true }],
      [`${BASE}/accounts/a1/select-use-case`, { use_ai: false, use_case_id: "uc1" }],
      [`${BASE}/accounts/a1/select-use-case`, { use_ai: true }],
      [`${BASE}/accounts/a1/commissions`, {}],
      [`${BASE}/commissions/c1/cancel`, { reason: "wrong use case" }],
      [`${BASE}/commissions/c1/deploy`],
      [`${BASE}/commissions/c1/revoke`, { reason: "prospect asked" }],
    ]);
    expect(vi.mocked(apiPatch).mock.calls).toEqual([
      [`${BASE}/accounts/a1/qualification`, { decision: "qualified", reason: "Partner intro" }],
      [`${BASE}/accounts/a1`, { paused: true }],
    ]);
  });

  it("patches settings at the enterprise settings path", async () => {
    vi.mocked(apiPatch).mockResolvedValue({});
    await enterpriseApi.updateSettings("ws-1", { outreach_live: false });
    expect(apiPatch).toHaveBeenCalledWith(`${BASE}/settings`, { outreach_live: false });
  });

  it("scopes enterprise query keys under the revenue engine root", () => {
    expect(queryKeys.revenueEngine.enterprise.account("ws-1", "a1").slice(0, 2)).toEqual(
      queryKeys.revenueEngine.all("ws-1"),
    );
  });
});

describe("parseImportPayload", () => {
  it("accepts a bare array or an accounts wrapper", () => {
    expect(parseImportPayload('[{"name":"Acme Credit"}]')).toEqual({
      accounts: [{ name: "Acme Credit" }],
    });
    expect(parseImportPayload('{"accounts":[{"name":"B"}]}').accounts).toHaveLength(1);
  });

  it("rejects rows without a name and non-JSON input", () => {
    expect(() => parseImportPayload('[{"website":"x.com"}]')).toThrow(/missing a "name"/);
    expect(() => parseImportPayload("{nope")).toThrow();
    expect(() => parseImportPayload('{"foo":1}')).toThrow(/accounts/);
  });
});

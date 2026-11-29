import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { EnterpriseSettings } from "@/lib/api/revenue-engine-enterprise";

import { EnterpriseSettingsPanel } from "./enterprise-settings";
import { EnterpriseAccounts } from "./enterprise-tab";

const { api } = vi.hoisted(() => ({
  api: {
    listAccounts: vi.fn(),
    importAccounts: vi.fn(),
    getSettings: vi.fn(),
    updateSettings: vi.fn(),
  },
}));

vi.mock("@/lib/api/revenue-engine-enterprise", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api/revenue-engine-enterprise")>(
    "@/lib/api/revenue-engine-enterprise",
  );
  return { ...actual, enterpriseApi: { ...actual.enterpriseApi, ...api } };
});

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

function renderWithClient(ui: ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

const settings: EnterpriseSettings = {
  account_budget_cents: 5000,
  allow_prospect_logo: false,
  brand_policy: "prospect_palette",
  deploy_target: "vercel",
  fork_timeout_seconds: 900,
  goal_max_rounds_harvest: 6,
  harvest_enabled: true,
  harvest_timeout_minutes: 360,
  kits_enabled: true,
  npx_binary: "npx",
  auto_deploy_verified: false,
  build_timeout_minutes: 60,
  goal_max_rounds_v1: 8,
  goal_max_rounds_v2: 6,
  node_binary: "node",
  commission_budget_cents: 2000,
  daily_send_cap: 10,
  demo_ttl_days: 30,
  enabled: true,
  estimated_acquisition_cost_cents: 0,
  estimated_build_cost_cents: 0,
  estimated_delivery_cost_cents: 0,
  ezcoder_max_turns: 50,
  global_kill_switch: false,
  kill_switch: false,
  max_build_attempts: 2,
  max_concurrent_builds: 1,
  max_concurrent_builds_per_account: 1,
  min_composite_score: 60,
  min_expected_contribution_cents: 0,
  monthly_budget_cents: 50000,
  outreach_live: false,
  paused: false,
  pilot_account_cap: 20,
  postal_address: null,
  target_contract_floor: 0,
  test_recipient_allowlist: ["ops@example.com"],
};

describe("EnterpriseAccounts", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows import and discovery actions when there are no accounts", async () => {
    api.listAccounts.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
    renderWithClient(<EnterpriseAccounts workspaceId="ws-1" />);

    expect(await screen.findByText("No enterprise accounts yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import pilot accounts" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run SEC discovery" })).toBeInTheDocument();
    expect(api.listAccounts).toHaveBeenCalledWith(
      "ws-1",
      expect.objectContaining({ sort: "expected_contribution", page: 1 }),
    );
  });

  it("validates pasted JSON before importing", async () => {
    const user = userEvent.setup();
    api.listAccounts.mockResolvedValue({ items: [], total: 0, page: 1, page_size: 25 });
    api.importAccounts.mockResolvedValue({
      accounts: [],
      created: 1,
      matched: 0,
      excluded: 0,
      evidence_added: 0,
      total: 1,
    });
    renderWithClient(<EnterpriseAccounts workspaceId="ws-1" />);

    await user.click(await screen.findByRole("button", { name: "Import pilot accounts" }));
    const textarea = screen.getByLabelText("Or paste JSON");
    await user.click(textarea);
    await user.paste('[{"website":"acme.com"}]');
    await user.click(screen.getByRole("button", { name: "Import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent('missing a "name"');
    expect(api.importAccounts).not.toHaveBeenCalled();

    await user.clear(textarea);
    await user.paste('[{"name":"Acme Credit"}]');
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() =>
      expect(api.importAccounts).toHaveBeenCalledWith("ws-1", {
        accounts: [{ name: "Acme Credit" }],
      }),
    );
  });

  it("renders account rows with status and expected contribution", async () => {
    api.listAccounts.mockResolvedValue({
      items: [
        {
          id: "a1",
          name: "Acme Credit Partners",
          domain: "acme.com",
          segment: "private_credit",
          status: "qualified",
          decision: "qualified",
          expected_contribution_cents: 1250000,
          excluded: false,
          kill_switch: false,
          paused: false,
          source: "import",
          spent_cents: 0,
          created_at: "2026-11-01T00:00:00Z",
          updated_at: "2026-11-01T00:00:00Z",
        },
      ],
      total: 1,
      page: 1,
      page_size: 25,
    });
    renderWithClient(<EnterpriseAccounts workspaceId="ws-1" />);
    expect(await screen.findByRole("button", { name: "Acme Credit Partners" })).toBeInTheDocument();
    expect(screen.getByText("$12,500.00")).toBeInTheDocument();
  });
});

describe("EnterpriseSettingsPanel", () => {
  beforeEach(() => vi.clearAllMocks());

  it("warns about the missing postal address and confirms before going live", async () => {
    const user = userEvent.setup();
    api.getSettings.mockResolvedValue(settings);
    api.updateSettings.mockResolvedValue({ ...settings, outreach_live: true });
    renderWithClient(<EnterpriseSettingsPanel workspaceId="ws-1" />);

    expect(
      await screen.findByText("Real sends blocked until a postal address is set"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("switch", { name: /Outreach live/ }));
    expect(api.updateSettings).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("button", { name: "Turn outreach live" }));
    await waitFor(() =>
      expect(api.updateSettings).toHaveBeenCalledWith("ws-1", { outreach_live: true }),
    );
  });
});

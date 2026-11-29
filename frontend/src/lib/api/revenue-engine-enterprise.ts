/**
 * Enterprise acquisition API client (Revenue Engine → Enterprise tab).
 *
 * Typed from the generated OpenAPI contract; never hand-type these shapes.
 */
import { apiGet, apiPatch, apiPost } from "@/lib/api";
import type { components, operations } from "@/lib/api/_generated";

type Schemas = components["schemas"];

export type EnterpriseAccountSummary = Schemas["EnterpriseAccountSummary"];
export type EnterpriseAccountDetail = Schemas["EnterpriseAccountDetail"];
export type EnterpriseAccountListResponse = Schemas["EnterpriseAccountListResponse"];
export type EnterpriseAccountUpdate = Schemas["AccountUpdate"];
export type EnterpriseEvidenceItem = Schemas["EvidenceItem"];
export type EnterpriseQualification = Schemas["QualificationResponse"];
export type EnterpriseQualificationOverride = Schemas["QualificationOverride"];
export type EnterpriseUseCase = Schemas["UseCaseItem"];
export type EnterpriseStakeholder = Schemas["StakeholderItem"];
export type EnterpriseTimelineEvent = Schemas["TimelineEvent"];
export type EnterpriseFunnel = Schemas["FunnelResponse"];
export type DemoCommission = Schemas["CommissionResponse"];
export type DemoCommissionGate = Schemas["GateStatus"];
export type DemoDeployResponse = Schemas["DeployResponse"];
export type VerificationCheckRequest = Schemas["VerificationCheckRequest"];
export type EnterpriseSettings = Schemas["EnterpriseSettingsResponse"];
export type EnterpriseSettingsUpdate = Schemas["EnterpriseSettingsUpdate"];
export type ImportAccountsRequest = Schemas["ImportAccountsRequest"];
export type ImportAccountsResponse = Schemas["ImportAccountsResponse"];
export type DiscoveryRunRequest = Schemas["DiscoveryRunRequest"];
export type DiscoveryRunResponse = Schemas["DiscoveryRunResponse"];

/**
 * The backend accepts `sort` (default `expected_contribution`), but the
 * committed OpenAPI snapshot predates it — widen until `make codegen` reruns.
 */
export type EnterpriseAccountSort =
  | "expected_contribution"
  | "composite_score"
  | "name"
  | "created_at";

export type EnterpriseAccountListParams = NonNullable<
  operations["list_accounts_api_v1_workspaces__workspace_id__revenue_engine_enterprise_accounts_get"]["parameters"]["query"]
> & { sort?: EnterpriseAccountSort };

export const EVIDENCE_KINDS = [
  { key: "verified_fact", label: "Verified facts" },
  { key: "industry_assumption", label: "Industry assumptions" },
  { key: "hypothesis", label: "Hypotheses" },
] as const;

export const ACCOUNT_STATUSES = [
  "discovered",
  "researched",
  "qualified",
  "disqualified",
  "excluded",
  "commissioned",
  "demo_ready",
  "in_outreach",
  "engaged",
  "won",
  "lost",
] as const;

export const ACCOUNT_SEGMENTS = [
  "private_credit",
  "cre",
  "lender",
  "private_equity",
  "other",
] as const;

/** Commission states that can still be cancelled (non-terminal, not deployed). */
export const CANCELLABLE_STATES = new Set([
  "queued",
  "building",
  "verifying",
  "remediation",
  "verified",
]);
export const RETRYABLE_STATES = new Set(["queued", "remediation", "rejected", "cancelled"]);

/** Mirrors backend `verification.GATE_ITEMS` (pre-deploy gate rows). */
export const VERIFICATION_GATE_ITEMS: Record<
  VerificationCheckRequest["category"],
  Record<string, string>
> = {
  functional: {
    "2.1": "Persona sign-in",
    "2.2": "Guided tour",
    "2.5": "No dead controls",
    "3.5": "Offline fallback (AI_DISABLED=1)",
    "6.1": "E2E golden path on production build",
    "6.2": "typecheck / lint / unit tests exit 0",
    "6.4": "evidence/ folder complete",
  },
  visual: {
    "4.1": "Loading / empty / error states",
    "5.1": "Accessibility (axe, zero serious/critical)",
    "5.2": "Responsive 390x844 and 1440x900",
  },
  domain: {
    "1.3": "No real data",
    "1.4": "No fabricated proof",
    "3.1": "Deterministic numbers",
    "3.3": "AI / Offline provenance labels",
  },
  security: {
    "1.1": "Independent-concept disclosure visible",
    "1.2": "Synthetic-data label",
    "7.2": "noindex meta + robots.txt configured",
    "7.3": "Non-identifying slug",
    "7.4": "Isolation, no secrets in repo/bundle/logs",
  },
};

const base = (workspaceId: string) => `/api/v1/workspaces/${workspaceId}/revenue-engine/enterprise`;

/** Drop empty filters but keep 0 and false (e.g. `excluded=false`). */
export function cleanEnterpriseParams<T extends object>(params: T): Partial<T> {
  return Object.fromEntries(
    Object.entries(params).filter(
      ([, value]) => value !== undefined && value !== null && value !== "",
    ),
  ) as Partial<T>;
}

/** Accept either `{accounts: [...]}` or a bare array (pilot_accounts.json shape). */
export function parseImportPayload(text: string): ImportAccountsRequest {
  const parsed: unknown = JSON.parse(text);
  const accounts = Array.isArray(parsed)
    ? parsed
    : parsed &&
        typeof parsed === "object" &&
        Array.isArray((parsed as { accounts?: unknown }).accounts)
      ? (parsed as { accounts: unknown[] }).accounts
      : null;
  if (!accounts)
    throw new Error("Expected a JSON array of accounts or an object with an `accounts` array.");
  const invalid = accounts.findIndex(
    (row) =>
      !row || typeof row !== "object" || typeof (row as { name?: unknown }).name !== "string",
  );
  if (invalid !== -1) throw new Error(`Account #${invalid + 1} is missing a "name".`);
  return { accounts: accounts as ImportAccountsRequest["accounts"] };
}

export const enterpriseApi = {
  getFunnel: (workspaceId: string) => apiGet<EnterpriseFunnel>(`${base(workspaceId)}/funnel`),
  getSettings: (workspaceId: string) => apiGet<EnterpriseSettings>(`${base(workspaceId)}/settings`),
  updateSettings: (workspaceId: string, body: EnterpriseSettingsUpdate) =>
    apiPatch<EnterpriseSettings>(`${base(workspaceId)}/settings`, body),

  listAccounts: (workspaceId: string, params: EnterpriseAccountListParams = {}) =>
    apiGet<EnterpriseAccountListResponse>(`${base(workspaceId)}/accounts`, {
      params: cleanEnterpriseParams(params),
    }),
  importAccounts: (workspaceId: string, body: ImportAccountsRequest) =>
    apiPost<ImportAccountsResponse>(`${base(workspaceId)}/accounts/import`, body),
  runDiscovery: (workspaceId: string, body: DiscoveryRunRequest) =>
    apiPost<DiscoveryRunResponse>(`${base(workspaceId)}/discovery/run`, body),

  getAccount: (workspaceId: string, accountId: string) =>
    apiGet<EnterpriseAccountDetail>(`${base(workspaceId)}/accounts/${accountId}`),
  updateAccount: (workspaceId: string, accountId: string, body: EnterpriseAccountUpdate) =>
    apiPatch<EnterpriseAccountDetail>(`${base(workspaceId)}/accounts/${accountId}`, body),
  research: (workspaceId: string, accountId: string, useAi = true) =>
    apiPost<EnterpriseAccountDetail>(`${base(workspaceId)}/accounts/${accountId}/research`, {
      use_ai: useAi,
    }),
  qualify: (
    workspaceId: string,
    accountId: string,
    body = { refresh_dossier: false, use_ai: true },
  ) => apiPost<EnterpriseQualification>(`${base(workspaceId)}/accounts/${accountId}/qualify`, body),
  overrideQualification: (
    workspaceId: string,
    accountId: string,
    body: EnterpriseQualificationOverride,
  ) =>
    apiPatch<EnterpriseQualification>(
      `${base(workspaceId)}/accounts/${accountId}/qualification`,
      body,
    ),
  selectUseCase: (workspaceId: string, accountId: string, useCaseId?: string | null) =>
    apiPost<EnterpriseUseCase>(
      `${base(workspaceId)}/accounts/${accountId}/select-use-case`,
      useCaseId ? { use_ai: false, use_case_id: useCaseId } : { use_ai: true },
    ),
  createCommission: (workspaceId: string, accountId: string, useCaseId?: string | null) =>
    apiPost<DemoCommission>(
      `${base(workspaceId)}/accounts/${accountId}/commissions`,
      cleanEnterpriseParams({ use_case_id: useCaseId }),
    ),

  getCommission: (workspaceId: string, commissionId: string) =>
    apiGet<DemoCommission>(`${base(workspaceId)}/commissions/${commissionId}`),
  cancelCommission: (workspaceId: string, commissionId: string, reason: string) =>
    apiPost<DemoCommission>(`${base(workspaceId)}/commissions/${commissionId}/cancel`, { reason }),
  retryCommission: (workspaceId: string, commissionId: string) =>
    apiPost<DemoCommission>(`${base(workspaceId)}/commissions/${commissionId}/retry`),
  recordVerification: (workspaceId: string, commissionId: string, body: VerificationCheckRequest) =>
    apiPost<DemoCommission>(`${base(workspaceId)}/commissions/${commissionId}/verification`, body),
  deployCommission: (workspaceId: string, commissionId: string) =>
    apiPost<DemoDeployResponse>(`${base(workspaceId)}/commissions/${commissionId}/deploy`),
  revokeCommission: (workspaceId: string, commissionId: string, reason: string) =>
    apiPost<DemoCommission>(`${base(workspaceId)}/commissions/${commissionId}/revoke`, { reason }),
};

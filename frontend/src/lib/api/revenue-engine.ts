/**
 * Apollo revenue-engine API client.
 *
 * Hand-typed against the DESIGN.md contract because several endpoints are not
 * in the generated OpenAPI spec yet. Replace with `Schemas[...]` once codegen
 * catches up.
 */
import { apiGet, apiPatch, apiPost, apiPut, apiDelete } from "@/lib/api";

// ---------- Settings / status ----------

export type OutreachMode = "approval_required" | "autonomous";

export interface SenderIdentity {
  from_email: string | null;
  from_name: string | null;
  reply_to: string | null;
}

export interface BookingConfig {
  calcom_event_type_id: string | null;
  booking_url: string | null;
  partner_user_ids: number[];
  meeting_length_minutes: number;
}

export interface RevenueEngineSettings {
  enabled: boolean;
  outreach_mode: OutreachMode;
  validated: boolean;
  prospecting_enabled: boolean;
  research_enabled: boolean;
  outreach_enabled: boolean;
  replies_enabled: boolean;
  deals_enabled: boolean;
  optimization_enabled: boolean;
  auto_apply_optimizations: boolean;
  daily_email_cap: number;
  daily_enrich_credit_cap: number;
  prospecting_interval_minutes: number;
  apollo_credit_cost_cents: number;
  llm_call_cost_cents: number;
  high_value_deal_threshold: number;
  stall_after_days: number;
  sender: SenderIdentity;
  booking: BookingConfig;
  physical_address: string | null;
  company_name: string | null;
  default_sequence_id: string | null;
}

export interface RevenueEngineSettingsResponse extends RevenueEngineSettings {
  autonomous_active: boolean;
}

export interface StageWorkerStatus {
  name: string;
  enabled: boolean;
  running: boolean;
}

export interface RevenueEngineStatus {
  enabled: boolean;
  autonomous_active: boolean;
  apollo_connected: boolean;
  resend_connected: boolean;
  calcom_connected: boolean;
  active_icps: number;
  pending_approvals: number;
  prospects_by_status: Record<string, number>;
  workers: StageWorkerStatus[];
  setup_gaps: string[];
}

// ---------- ICPs ----------

export interface ApolloFilters {
  person_titles?: string[];
  person_seniorities?: string[];
  person_locations?: string[];
  q_organization_keyword_tags?: string[];
  organization_num_employees_ranges?: string[];
  [key: string]: unknown;
}

export interface Icp {
  id: string;
  workspace_id: string;
  name: string;
  description: string | null;
  value_proposition: string | null;
  is_active: boolean;
  mission_id: string | null;
  apollo_filters: ApolloFilters;
  scoring_weights: Record<string, unknown>;
  min_fit_score: number;
  daily_prospect_cap: number;
  search_cursor: Record<string, unknown>;
  optimization_state: Record<string, unknown>;
  last_run_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface IcpPreset {
  key: string;
  name: string;
  description: string;
  apollo_filters: ApolloFilters;
  min_fit_score: number;
}

export interface IcpFromPresetRequest {
  preset: string;
  name?: string;
  value_proposition?: string;
  mission_id?: string;
}

export interface IcpUpdateRequest {
  name?: string;
  description?: string | null;
  value_proposition?: string | null;
  is_active?: boolean;
  apollo_filters?: ApolloFilters;
  min_fit_score?: number;
  daily_prospect_cap?: number;
  reset_cursor?: boolean;
}

export interface ProspectingRunResult {
  icp_id: string;
  searched: number;
  already_known: number;
  skipped_low_fit: number;
  enriched: number;
  created: number;
  merged: number;
  suppressed: number;
  credits_used: number;
  exhausted: boolean;
  budget: number;
}

// ---------- Prospects ----------

export interface ProspectSummary {
  id: string;
  full_name: string | null;
  title: string | null;
  company_name: string | null;
  email: string | null;
  fit_score: number | null;
  lead_score: number | null;
  status: string;
  icp_id: string | null;
  research_summary: string | null;
  researched_at: string | null;
  last_contacted_at: string | null;
  enrollment_status: string | null;
  current_step: number | null;
}

export interface BuyingSignal {
  type?: string;
  detail?: string;
  strength?: string | number;
}

export interface ProspectResearch {
  summary?: string;
  business_needs?: string[];
  buying_signals?: BuyingSignal[];
  personalization_angles?: string[];
  pain_hypotheses?: string[];
  recommended_offer_angle?: string;
  talking_points?: string[];
  risk_flags?: string[];
  confidence?: number;
  model?: string;
  generated_at?: string;
}

export interface ProspectDetail extends ProspectSummary {
  linkedin_url: string | null;
  website_url: string | null;
  location_label: string | null;
  research: ProspectResearch;
  fit_reasons: string[];
  signals: {
    signal_type: string;
    strength: number | string | null;
    source: string | null;
    payload: Record<string, unknown>;
  }[];
  events: {
    event_type: string;
    occurred_at: string;
    step_index: number | null;
    payload: Record<string, unknown>;
  }[];
  attempts: {
    step_index: number;
    channel: string;
    status: string;
    rendered_subject: string | null;
    rendered_body: string | null;
    scheduled_at: string | null;
    sent_at: string | null;
    pending_action_id: string | null;
  }[];
}

export interface PageResult<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export interface ProspectListParams {
  status?: string;
  icp_id?: string;
  min_fit?: number;
  q?: string;
  page?: number;
  page_size?: number;
}

export interface EnrollResult {
  enrollment_id: string;
  sequence_id: string;
  status: string;
}

// ---------- Replies ----------

export type ReplyClassification =
  | "interested"
  | "question"
  | "not_now"
  | "not_interested"
  | "unsubscribe"
  | "out_of_office"
  | "referral"
  | "bounce"
  | "other";

export interface ReplyItem {
  id: string;
  prospect_id: string | null;
  prospect_name: string | null;
  company_name: string | null;
  from_email: string | null;
  subject: string | null;
  excerpt: string | null;
  classification: string | null;
  confidence: number | null;
  received_at: string;
  suggested_action: string | null;
  pending_action_id: string | null;
  opportunity_id: string | null;
  meeting_booked: boolean;
}

export interface ReplyListParams {
  classification?: string;
  page?: number;
  page_size?: number;
}

// ---------- Deals ----------

export type ProposalStatus = "none" | "drafted" | "pending_approval" | "sent";

export interface DealItem {
  opportunity_id: string;
  name: string;
  contact_name: string | null;
  company_name: string | null;
  amount: number | null;
  currency: string | null;
  stage_name: string | null;
  status: string;
  probability: number | null;
  health: string;
  days_since_activity: number | null;
  stalled: boolean;
  next_action: string | null;
  next_action_pending_action_id: string | null;
  proposal_status: ProposalStatus | string;
  last_event_at: string | null;
}

export interface ProposalDraft {
  title: string;
  summary: string;
  sections: { heading: string; body: string }[];
  price: number | string | null;
  terms: string | null;
}

export interface ProposalResult {
  pending_action_id: string;
  proposal: ProposalDraft;
}

// ---------- Metrics ----------

export interface MetricsFunnel {
  sourced: number;
  enriched: number;
  researched: number;
  enrolled: number;
  emails_sent: number;
  replies: number;
  positive_replies: number;
  qualified: number;
  meetings_booked: number;
  opportunities: number;
  proposals_sent: number;
  deals_won: number;
  deals_lost: number;
  unsubscribed: number;
  bounced: number;
}

export interface MetricsRates {
  reply_rate: number;
  positive_reply_rate: number;
  meeting_rate: number;
  opportunity_rate: number;
  win_rate: number;
  sourced_to_meeting_rate: number;
}

export interface RevenueEngineMetrics {
  window_days: number;
  start: string;
  end: string;
  funnel: MetricsFunnel;
  rates: MetricsRates;
  pipeline_value: number;
  closed_revenue: number;
  total_cost_cents: number;
  cost_per_meeting_cents: number | null;
  acquisition_cost_cents: number | null;
  roi: number | null;
  by_icp: {
    icp_id: string | null;
    name: string;
    sourced: number;
    emails_sent: number;
    replies: number;
    meetings_booked: number;
    deals_won: number;
    revenue: number;
    cost_cents: number;
  }[];
  by_step: {
    sequence_id: string | null;
    step_index: number;
    sent: number;
    replies: number;
    reply_rate: number;
  }[];
  timeseries: {
    date: string;
    sourced: number;
    emails_sent: number;
    replies: number;
    meetings_booked: number;
  }[];
}

// ---------- Optimizations ----------

export interface OptimizationItem {
  id: string;
  kind: "icp_weights" | "sequence_step" | "targeting" | string;
  icp_id: string | null;
  title: string;
  rationale: string | null;
  change: Record<string, unknown>;
  status: "proposed" | "pending_approval" | "applied" | "rejected" | string;
  pending_action_id: string | null;
  created_at: string;
}

// ---------- Client ----------

function base(workspaceId: string): string {
  return `/api/v1/workspaces/${workspaceId}/revenue-engine`;
}

/** Drop empty filter values so the backend sees only intended params. */
export function cleanParams<T extends object>(params: T): Partial<T> {
  return Object.fromEntries(
    Object.entries(params).filter(
      ([, value]) => value !== undefined && value !== null && value !== "",
    ),
  ) as Partial<T>;
}

export const revenueEngineApi = {
  getStatus: (workspaceId: string) => apiGet<RevenueEngineStatus>(`${base(workspaceId)}/status`),
  getSettings: (workspaceId: string) =>
    apiGet<RevenueEngineSettingsResponse>(`${base(workspaceId)}/settings`),
  updateSettings: (workspaceId: string, settings: RevenueEngineSettings) =>
    apiPut<RevenueEngineSettingsResponse>(`${base(workspaceId)}/settings`, settings),

  listIcpPresets: (workspaceId: string) => apiGet<IcpPreset[]>(`${base(workspaceId)}/icp-presets`),
  listIcps: (workspaceId: string) => apiGet<Icp[]>(`${base(workspaceId)}/icps`),
  createIcpFromPreset: (workspaceId: string, body: IcpFromPresetRequest) =>
    apiPost<Icp>(`${base(workspaceId)}/icps/from-preset`, cleanParams(body)),
  updateIcp: (workspaceId: string, icpId: string, body: IcpUpdateRequest) =>
    apiPatch<Icp>(`${base(workspaceId)}/icps/${icpId}`, body),
  deleteIcp: (workspaceId: string, icpId: string) =>
    apiDelete(`${base(workspaceId)}/icps/${icpId}`),
  runIcp: (workspaceId: string, icpId: string) =>
    apiPost<ProspectingRunResult>(`${base(workspaceId)}/icps/${icpId}/run`),

  listProspects: (workspaceId: string, params: ProspectListParams = {}) =>
    apiGet<PageResult<ProspectSummary>>(`${base(workspaceId)}/prospects`, {
      params: cleanParams(params),
    }),
  getProspect: (workspaceId: string, prospectId: string) =>
    apiGet<ProspectDetail>(`${base(workspaceId)}/prospects/${prospectId}`),
  researchProspect: (workspaceId: string, prospectId: string) =>
    apiPost<ProspectDetail>(`${base(workspaceId)}/prospects/${prospectId}/research`),
  enrollProspect: (workspaceId: string, prospectId: string, sequenceId?: string) =>
    apiPost<EnrollResult>(
      `${base(workspaceId)}/prospects/${prospectId}/enroll`,
      sequenceId ? { sequence_id: sequenceId } : {},
    ),
  suppressProspect: (workspaceId: string, prospectId: string, reason?: string) =>
    apiPost<void>(
      `${base(workspaceId)}/prospects/${prospectId}/suppress`,
      reason ? { reason } : {},
    ),

  listReplies: (workspaceId: string, params: ReplyListParams = {}) =>
    apiGet<PageResult<ReplyItem>>(`${base(workspaceId)}/replies`, {
      params: cleanParams(params),
    }),
  reprocessReply: (workspaceId: string, eventId: string) =>
    apiPost<ReplyItem>(`${base(workspaceId)}/replies/${eventId}/reprocess`),

  listDeals: (workspaceId: string, stalledOnly = false) =>
    apiGet<DealItem[]>(`${base(workspaceId)}/deals`, {
      params: { stalled_only: stalledOnly },
    }),
  draftProposal: (workspaceId: string, opportunityId: string) =>
    apiPost<ProposalResult>(`${base(workspaceId)}/deals/${opportunityId}/proposal`),
  recomputeNextAction: (workspaceId: string, opportunityId: string) =>
    apiPost<DealItem>(`${base(workspaceId)}/deals/${opportunityId}/next-action`),

  getMetrics: (workspaceId: string, days = 30, icpId?: string) =>
    apiGet<RevenueEngineMetrics>(`${base(workspaceId)}/metrics`, {
      params: cleanParams({ days, icp_id: icpId }),
    }),

  listOptimizations: (workspaceId: string) =>
    apiGet<OptimizationItem[]>(`${base(workspaceId)}/optimizations`),
  runOptimizer: (workspaceId: string) =>
    apiPost<OptimizationItem[]>(`${base(workspaceId)}/optimizations/run`),
};

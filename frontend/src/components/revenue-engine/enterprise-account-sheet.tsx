"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, CircleDashed, ExternalLink, XCircle } from "lucide-react";
import { useState, type ReactNode } from "react";
import { toast } from "sonner";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { PageEmptyState } from "@/components/ui/page-state";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import {
  CANCELLABLE_STATES,
  EVIDENCE_KINDS,
  RETRYABLE_STATES,
  VERIFICATION_GATE_ITEMS,
  enterpriseApi,
  type DemoCommission,
  type EnterpriseAccountDetail,
  type EnterpriseQualification,
  type EnterpriseQualificationOverride,
} from "@/lib/api/revenue-engine-enterprise";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import {
  AccountStatusBadge,
  CommissionStateBadge,
  ConfirmAction,
  DecisionBadge,
  formatConfidence,
  toText,
} from "./enterprise-shared";
import { QueryState, formatCents, formatDateTime, formatMoney, humanize } from "./shared";

const ACTIVE_STATES = new Set(["queued", "building", "verifying", "remediation"]);

function Section({
  title,
  children,
  action,
}: {
  title: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <section className="space-y-2 rounded-lg border p-3" aria-label={title}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-medium">{title}</h3>
        {action}
      </div>
      {children}
    </section>
  );
}

function Muted({ children }: { children: ReactNode }) {
  return <p className="text-sm text-muted-foreground">{children}</p>;
}

function TextList({ items }: { items: unknown[] | undefined }) {
  if (!items || items.length === 0) return null;
  return (
    <ul className="list-disc space-y-0.5 pl-5 text-sm text-muted-foreground">
      {items.map((item, index) => (
        <li key={index}>{toText(item)}</li>
      ))}
    </ul>
  );
}

function SourceLink({ url }: { url: string | null | undefined }) {
  if (!url) return null;
  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer noopener"
      className="inline-flex items-center gap-1 break-all text-xs underline"
    >
      Source <ExternalLink className="size-3" aria-hidden="true" />
    </a>
  );
}

function EvidenceSection({ account }: { account: EnterpriseAccountDetail }) {
  const evidence = account.evidence ?? {};
  return (
    <Section title="Evidence">
      <div className="space-y-3">
        {EVIDENCE_KINDS.map(({ key, label }) => {
          const items = evidence[key] ?? [];
          return (
            <div key={key} className="space-y-1">
              <h4 className="text-sm font-medium">
                {label} <span className="text-muted-foreground">({items.length})</span>
              </h4>
              {items.length === 0 ? (
                <Muted>None recorded.</Muted>
              ) : (
                <ul className="space-y-2">
                  {items.map((item) => (
                    <li key={item.id} className="space-y-0.5 text-sm">
                      <p>{item.claim}</p>
                      {item.excerpt ? (
                        <p className="text-xs text-muted-foreground">“{item.excerpt}”</p>
                      ) : null}
                      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                        <Badge variant="outline">
                          {formatConfidence(item.confidence)} confidence
                        </Badge>
                        <span>{humanize(item.category)}</span>
                        <SourceLink url={item.source_url} />
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          );
        })}
      </div>
    </Section>
  );
}

function DossierSection({ account }: { account: EnterpriseAccountDetail }) {
  const entries = Object.entries(account.dossier ?? {}).filter(
    ([, value]) => value !== null && value !== undefined && value !== "",
  );
  return (
    <Section title="Dossier">
      {entries.length === 0 ? (
        <Muted>No dossier yet — run research.</Muted>
      ) : (
        <div className="space-y-2">
          {entries.map(([key, value]) => (
            <div key={key} className="space-y-0.5">
              <h4 className="text-sm font-medium">{humanize(key)}</h4>
              {Array.isArray(value) ? <TextList items={value} /> : <Muted>{toText(value)}</Muted>}
            </div>
          ))}
          <p className="text-xs text-muted-foreground">
            Generated {formatDateTime(account.dossier_generated_at)}
            {account.dossier_model ? ` · ${account.dossier_model}` : ""}
          </p>
        </div>
      )}
    </Section>
  );
}

function dimensionScore(value: unknown): { score: string; rationale: string } {
  if (value && typeof value === "object") {
    const dim = value as { score?: unknown; rationale?: unknown };
    return {
      score: typeof dim.score === "number" ? `${dim.score}/5` : "—",
      rationale: toText(dim.rationale),
    };
  }
  return { score: toText(value) || "—", rationale: "" };
}

function ScorecardSection({
  account,
  workspaceId,
  onDone,
}: {
  account: EnterpriseAccountDetail;
  workspaceId: string;
  onDone: () => void;
}) {
  const q: EnterpriseQualification | null | undefined = account.qualification;
  const [decision, setDecision] =
    useState<EnterpriseQualificationOverride["decision"]>("needs_review");
  const [reason, setReason] = useState("");
  const override = useMutation({
    mutationFn: () =>
      enterpriseApi.overrideQualification(workspaceId, account.id, {
        decision,
        reason: reason.trim(),
      }),
    onSuccess: () => {
      toast.success("Override recorded as a new scorecard version");
      setReason("");
      onDone();
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Could not record override.")),
  });

  if (!q) {
    return (
      <Section title="Scorecard">
        <Muted>Not qualified yet — run qualify to score the nine dimensions.</Muted>
      </Section>
    );
  }
  return (
    <Section title={`Scorecard · v${q.version}`}>
      <div className="grid grid-cols-2 gap-2 text-sm sm:grid-cols-3">
        <div>
          <p className="text-xs text-muted-foreground">Decision</p>
          <DecisionBadge decision={q.decision} />
        </div>
        <div>
          <p className="text-xs text-muted-foreground">Composite</p>
          <p className="font-medium">{q.composite_score}</p>
        </div>
        <div>
          <p className="text-xs text-muted-foreground">Expected contribution</p>
          <p className="font-medium">{formatCents(q.expected_contribution_cents)}</p>
        </div>
        <div>
          <p className="text-xs text-muted-foreground">Win probability</p>
          <p>{formatConfidence(q.win_probability)}</p>
        </div>
        <div>
          <p className="text-xs text-muted-foreground">Contract value</p>
          <p>
            {formatMoney(q.contract_value_low)} – {formatMoney(q.contract_value_high)}
          </p>
        </div>
        <div>
          <p className="text-xs text-muted-foreground">Acq. + delivery cost</p>
          <p>
            {formatCents(q.acquisition_cost_cents)} + {formatCents(q.delivery_cost_cents)}
          </p>
        </div>
      </div>
      <dl className="divide-y text-sm">
        {Object.entries(q.dimensions ?? {}).map(([name, value]) => {
          const dim = dimensionScore(value);
          return (
            <div key={name} className="flex flex-col gap-0.5 py-1.5 sm:flex-row sm:gap-3">
              <dt className="sm:w-48 sm:shrink-0">
                {humanize(name)} <span className="font-medium">{dim.score}</span>
              </dt>
              <dd className="text-muted-foreground">{dim.rationale}</dd>
            </div>
          );
        })}
      </dl>
      <TextList items={q.reasons} />
      {q.override_note ? (
        <p className="text-sm">
          <span className="font-medium">Override reason: </span>
          {q.override_note}
        </p>
      ) : null}

      <div className="space-y-2 border-t pt-3">
        <h4 className="text-sm font-medium">Override decision</h4>
        <div className="flex flex-col gap-2 sm:flex-row">
          <Select value={decision} onValueChange={(v) => setDecision(v as typeof decision)}>
            <SelectTrigger className="sm:w-44" aria-label="Override decision">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="qualified">Qualified</SelectItem>
              <SelectItem value="needs_review">Needs review</SelectItem>
              <SelectItem value="disqualified">Disqualified</SelectItem>
            </SelectContent>
          </Select>
          <Textarea
            aria-label="Override reason"
            placeholder="Reason (required, kept with the new version)"
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            className="min-h-9"
          />
        </div>
        <Button
          size="sm"
          variant="outline"
          disabled={!reason.trim() || override.isPending}
          onClick={() => override.mutate()}
        >
          {override.isPending ? "Saving…" : "Record override"}
        </Button>
      </div>

      {(account.qualification_history ?? []).length > 1 ? (
        <div className="space-y-1 border-t pt-3">
          <h4 className="text-sm font-medium">Version history</h4>
          <ul className="space-y-1 text-xs text-muted-foreground">
            {(account.qualification_history ?? []).map((version) => (
              <li key={version.id}>
                v{version.version} · {humanize(version.decision)} · {version.composite_score} ·{" "}
                {formatDateTime(version.created_at)}
                {version.override_note ? ` · override: ${version.override_note}` : ""}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </Section>
  );
}

function GateItems({ commission }: { commission: DemoCommission }) {
  const recorded = (commission.verification ?? {}) as Record<
    string,
    Record<string, { passed?: boolean }>
  >;
  return (
    <div className="space-y-2">
      <p className="text-sm">
        Verification gate:{" "}
        <span className="font-medium">
          {commission.gate.passed ? "passed" : commission.gate.complete ? "failed" : "incomplete"}
        </span>
      </p>
      <div className="grid gap-2 sm:grid-cols-2">
        {Object.entries(VERIFICATION_GATE_ITEMS).map(([category, items]) => (
          <div key={category} className="space-y-0.5">
            <h5 className="text-xs font-medium uppercase text-muted-foreground">{category}</h5>
            <ul className="space-y-0.5 text-xs">
              {Object.entries(items).map(([id, label]) => {
                const passed = recorded[category]?.[id]?.passed;
                const icon =
                  passed === true ? (
                    <CheckCircle2 className="size-3.5 text-success" aria-hidden="true" />
                  ) : passed === false ? (
                    <XCircle className="size-3.5 text-destructive" aria-hidden="true" />
                  ) : (
                    <CircleDashed className="size-3.5 text-muted-foreground" aria-hidden="true" />
                  );
                const state =
                  passed === true ? "passed" : passed === false ? "failed" : "not recorded";
                return (
                  <li key={id} className="flex items-center gap-1.5">
                    {icon}
                    <span>
                      {id} {label}
                      <span className="sr-only"> — {state}</span>
                    </span>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </div>
    </div>
  );
}

function CommissionCard({
  commission,
  workspaceId,
  onDone,
}: {
  commission: DemoCommission;
  workspaceId: string;
  onDone: () => void;
}) {
  const [passcode, setPasscode] = useState<string | null>(null);
  const run = useMutation({
    mutationFn: async (action: {
      kind: "cancel" | "retry" | "deploy" | "revoke";
      reason?: string;
    }) => {
      switch (action.kind) {
        case "cancel":
          return enterpriseApi.cancelCommission(workspaceId, commission.id, action.reason ?? "");
        case "retry":
          return enterpriseApi.retryCommission(workspaceId, commission.id);
        case "revoke":
          return enterpriseApi.revokeCommission(workspaceId, commission.id, action.reason ?? "");
        case "deploy": {
          const result = await enterpriseApi.deployCommission(workspaceId, commission.id);
          setPasscode(result.passcode);
          return result.commission;
        }
      }
    },
    onSuccess: (_data, action) => {
      toast.success(`Commission ${action.kind} requested`);
      onDone();
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Commission action failed.")),
  });
  const state = commission.state;
  const history = (commission.history ?? []) as Array<Record<string, unknown>>;

  return (
    <div className="space-y-3 rounded-md border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <CommissionStateBadge state={state} />
          <span className="text-xs text-muted-foreground">
            attempt {commission.attempts}/{commission.max_attempts} ·{" "}
            {formatCents(commission.cost_cents)} of {formatCents(commission.budget_cents)}
          </span>
        </div>
        <div className="flex flex-wrap gap-2">
          {RETRYABLE_STATES.has(state) ? (
            <Button
              size="sm"
              variant="outline"
              disabled={run.isPending}
              onClick={() => run.mutate({ kind: "retry" })}
            >
              Retry
            </Button>
          ) : null}
          {state === "verified" ? (
            <ConfirmAction
              title="Deploy this demo?"
              description="The verified demo will be published to a passcode-protected URL. The passcode is shown once."
              confirmLabel="Deploy"
              pending={run.isPending}
              onConfirm={() => run.mutateAsync({ kind: "deploy" })}
              trigger={(open) => (
                <Button size="sm" onClick={open}>
                  Deploy
                </Button>
              )}
            />
          ) : null}
          {CANCELLABLE_STATES.has(state) ? (
            <ConfirmAction
              title="Cancel this build?"
              description="The build stops and the commission ends as cancelled. You can retry later."
              confirmLabel="Cancel build"
              reasonLabel="Reason"
              destructive
              pending={run.isPending}
              onConfirm={(reason) => run.mutateAsync({ kind: "cancel", reason })}
              trigger={(open) => (
                <Button size="sm" variant="outline" onClick={open}>
                  Cancel
                </Button>
              )}
            />
          ) : null}
          {state === "deployed" ? (
            <ConfirmAction
              title="Revoke this demo?"
              description="The deployment is taken down and the link stops working for the prospect."
              confirmLabel="Revoke"
              reasonLabel="Reason"
              destructive
              pending={run.isPending}
              onConfirm={(reason) => run.mutateAsync({ kind: "revoke", reason })}
              trigger={(open) => (
                <Button size="sm" variant="destructive" onClick={open}>
                  Revoke
                </Button>
              )}
            />
          ) : null}
        </div>
      </div>
      <p className="text-sm">{commission.goal}</p>
      <Muted>
        {commission.metrics.kit_id
          ? `${commission.metrics.kit_id} ${commission.metrics.kit_version ?? ""} · ${commission.metrics.modules_reused_count} reused modules`
          : "No kit selected"}
        {commission.metrics.build_seconds != null
          ? ` · ${Math.round(commission.metrics.build_seconds)}s build`
          : ""}
        {commission.metrics.harvest_status
          ? ` · Harvest: ${humanize(commission.metrics.harvest_status)}`
          : ""}
      </Muted>
      {commission.blocked_reason ? (
        <Muted>Blocked: {humanize(commission.blocked_reason)}</Muted>
      ) : null}
      {commission.failure_reason ? (
        <p className="text-sm text-destructive">Failure: {commission.failure_reason}</p>
      ) : null}
      {commission.deployed_url ? (
        <p className="text-sm">
          <a
            href={commission.deployed_url}
            target="_blank"
            rel="noreferrer noopener"
            className="break-all underline"
          >
            {commission.deployed_url}
          </a>
          {commission.expires_at ? (
            <span className="text-muted-foreground">
              {" "}
              · expires {formatDateTime(commission.expires_at)}
            </span>
          ) : null}
        </p>
      ) : null}
      {passcode ? (
        <Alert>
          <AlertTitle>Demo passcode (shown once)</AlertTitle>
          <AlertDescription>
            <code className="font-mono text-base">{passcode}</code>
            <span className="block text-xs">Copy it now — it cannot be retrieved again.</span>
          </AlertDescription>
        </Alert>
      ) : null}
      <GateItems commission={commission} />
      {history.length > 0 ? (
        <ol
          className="space-y-0.5 border-l pl-3 text-xs text-muted-foreground"
          aria-label="State timeline"
        >
          {history.map((entry, index) => (
            <li key={index}>
              {formatDateTime(toText(entry.at))} · {humanize(toText(entry.from))} →{" "}
              {humanize(toText(entry.to))}
              {entry.reason ? ` · ${toText(entry.reason)}` : ""}
              {entry.actor ? ` (${toText(entry.actor)})` : ""}
            </li>
          ))}
        </ol>
      ) : null}
    </div>
  );
}

function AccountDetailView({
  account,
  workspaceId,
}: {
  account: EnterpriseAccountDetail;
  workspaceId: string;
}) {
  const queryClient = useQueryClient();
  const refresh = () => {
    void queryClient.invalidateQueries({
      queryKey: queryKeys.revenueEngine.enterprise.all(workspaceId),
    });
  };
  const action = useMutation({
    mutationFn: async (
      kind: "research" | "qualify" | "select" | "commission",
    ): Promise<unknown> => {
      switch (kind) {
        case "research":
          return enterpriseApi.research(workspaceId, account.id);
        case "qualify":
          return enterpriseApi.qualify(workspaceId, account.id);
        case "select":
          return enterpriseApi.selectUseCase(workspaceId, account.id);
        case "commission":
          return enterpriseApi.createCommission(workspaceId, account.id, selectedUseCase?.id);
      }
    },
    onSuccess: (_data, kind) => {
      toast.success(kind === "commission" ? "Demo build queued" : `${humanize(kind)} complete`);
      refresh();
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Action failed.")),
  });
  const update = useMutation({
    mutationFn: (body: Parameters<typeof enterpriseApi.updateAccount>[2]) =>
      enterpriseApi.updateAccount(workspaceId, account.id, body),
    onSuccess: () => refresh(),
    onError: (error) => toast.error(getApiErrorMessage(error, "Could not update account.")),
  });
  const pinUseCase = useMutation({
    mutationFn: (useCaseId: string) =>
      enterpriseApi.selectUseCase(workspaceId, account.id, useCaseId),
    onSuccess: () => {
      toast.success("Use case selected");
      refresh();
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Could not select use case.")),
  });

  const useCases = account.use_cases ?? [];
  const selectedUseCase = useCases.find((uc) => uc.selected);
  const stakeholders = account.stakeholders ?? [];
  const commissions = account.commissions ?? [];
  const timeline = (account.timeline ?? []).filter((event) => event.event_type.startsWith("ea_"));
  const busy = action.isPending;

  return (
    <div className="space-y-4 px-4 pb-6">
      <div className="grid grid-cols-2 gap-2 text-sm">
        <span className="text-muted-foreground">Status</span>
        <span>
          <AccountStatusBadge status={account.status} />
        </span>
        <span className="text-muted-foreground">Segment</span>
        <span>{humanize(account.segment)}</span>
        <span className="text-muted-foreground">Website</span>
        <span className="break-all">
          {account.website_url ? (
            <a
              href={account.website_url}
              target="_blank"
              rel="noreferrer noopener"
              className="underline"
            >
              {account.domain ?? account.website_url}
            </a>
          ) : (
            (account.domain ?? "—")
          )}
        </span>
        <span className="text-muted-foreground">CIK / CRD</span>
        <span>
          {account.cik ?? "—"} / {account.crd ?? "—"}
        </span>
        <span className="text-muted-foreground">Spent</span>
        <span>{formatCents(account.spent_cents)}</span>
        <span className="text-muted-foreground">Source</span>
        <span>{humanize(account.source)}</span>
      </div>
      {account.is_current_client || account.is_restricted || account.is_suppressed ? (
        <Alert variant="destructive">
          <AlertTitle>Do not contact</AlertTitle>
          <AlertDescription>
            {[
              account.is_current_client && "current client",
              account.is_restricted && "restricted",
              account.is_suppressed && "suppressed",
            ]
              .filter(Boolean)
              .join(", ")}
          </AlertDescription>
        </Alert>
      ) : null}

      <Section title="Controls">
        <div className="flex flex-wrap items-center gap-4">
          <div className="flex items-center gap-2">
            <Switch
              id="ea-account-paused"
              checked={account.paused}
              disabled={update.isPending}
              onCheckedChange={(checked) => update.mutate({ paused: checked })}
            />
            <Label htmlFor="ea-account-paused">{account.paused ? "Paused" : "Active"}</Label>
          </div>
          <div className="flex items-center gap-2">
            <Switch
              id="ea-account-kill"
              checked={account.kill_switch}
              disabled={update.isPending}
              onCheckedChange={(checked) => update.mutate({ kill_switch: checked })}
            />
            <Label htmlFor="ea-account-kill">Account kill switch</Label>
          </div>
          {account.excluded ? (
            <Button
              size="sm"
              variant="outline"
              disabled={update.isPending}
              onClick={() => update.mutate({ excluded: false, exclusion_reason: null })}
            >
              Include again
            </Button>
          ) : (
            <ConfirmAction
              title="Exclude this account?"
              description="Excluded accounts are skipped by qualification, builds and outreach."
              confirmLabel="Exclude"
              reasonLabel="Exclusion reason"
              destructive
              pending={update.isPending}
              onConfirm={(reason) =>
                update.mutateAsync({ excluded: true, exclusion_reason: reason })
              }
              trigger={(open) => (
                <Button size="sm" variant="outline" onClick={open}>
                  Exclude
                </Button>
              )}
            />
          )}
        </div>
        {account.excluded ? <Muted>Excluded: {account.exclusion_reason ?? "—"}</Muted> : null}
      </Section>

      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={() => action.mutate("research")}
        >
          Research
        </Button>
        <Button
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={() => action.mutate("qualify")}
        >
          Qualify
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => action.mutate("select")}>
          Select use case
        </Button>
        <Button
          size="sm"
          disabled={busy || account.excluded || account.paused || account.kill_switch}
          onClick={() => action.mutate("commission")}
        >
          Commission demo
        </Button>
      </div>

      <EvidenceSection account={account} />
      <DossierSection account={account} />
      <ScorecardSection account={account} workspaceId={workspaceId} onDone={refresh} />

      <Section title="Use cases">
        {useCases.length === 0 ? (
          <Muted>No use cases yet — run qualify or select use case.</Muted>
        ) : (
          <ul className="space-y-3">
            {useCases.map((uc) => (
              <li key={uc.id} className="space-y-1 text-sm">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-medium">
                    {uc.title}
                    {uc.selected ? (
                      <Badge variant="secondary" className="ml-2">
                        Selected
                      </Badge>
                    ) : null}
                  </span>
                  {!uc.selected ? (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={pinUseCase.isPending}
                      onClick={() => pinUseCase.mutate(uc.id)}
                    >
                      Use this
                    </Button>
                  ) : null}
                </div>
                <p className="text-muted-foreground">{uc.problem}</p>
                <p>
                  Annual value {formatMoney(uc.annual_value_low)} –{" "}
                  {formatMoney(uc.annual_value_high)} · score {uc.score} · feasibility{" "}
                  {uc.feasibility}
                </p>
                {(uc.assumptions ?? []).length > 0 ? (
                  <>
                    <h4 className="text-xs font-medium">Assumptions</h4>
                    <TextList items={uc.assumptions} />
                  </>
                ) : null}
                {(uc.unknowns ?? []).length > 0 ? (
                  <>
                    <h4 className="text-xs font-medium">Unknowns</h4>
                    <TextList items={uc.unknowns} />
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Section title="Stakeholders">
        {stakeholders.length === 0 ? (
          <Muted>No stakeholders identified yet.</Muted>
        ) : (
          <ul className="space-y-2 text-sm">
            {stakeholders.map((person) => (
              <li key={person.id} className="space-y-0.5">
                <p>
                  <span className="font-medium">{person.name}</span>
                  {person.title ? ` · ${person.title}` : ""} · {humanize(person.role)}
                </p>
                <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <Badge variant="outline">{formatConfidence(person.confidence)} confidence</Badge>
                  <SourceLink url={person.source_url} />
                </div>
                <TextList items={person.likely_objections} />
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Section title="Demo commissions">
        {commissions.length === 0 ? (
          <Muted>No demo commissioned yet.</Muted>
        ) : (
          <div className="space-y-3">
            {commissions.map((commission) => (
              <CommissionCard
                key={commission.id}
                commission={commission}
                workspaceId={workspaceId}
                onDone={refresh}
              />
            ))}
          </div>
        )}
      </Section>

      <Section title="Event timeline">
        {timeline.length === 0 ? (
          <Muted>No events yet.</Muted>
        ) : (
          <ol className="space-y-1 border-l pl-3 text-xs">
            {timeline.map((event) => (
              <li key={event.id}>
                <span className="font-medium">
                  {humanize(event.event_type.replace(/^ea_/, ""))}
                </span>
                <span className="text-muted-foreground">
                  {" "}
                  · {formatDateTime(event.occurred_at)}
                  {event.cost_cents ? ` · ${formatCents(event.cost_cents)}` : ""}
                </span>
              </li>
            ))}
          </ol>
        )}
      </Section>
    </div>
  );
}

export function EnterpriseAccountSheet({
  workspaceId,
  accountId,
  onOpenChange,
}: {
  workspaceId: string;
  accountId: string | null;
  onOpenChange: (open: boolean) => void;
}) {
  const query = useQuery({
    queryKey: queryKeys.revenueEngine.enterprise.account(workspaceId, accountId ?? ""),
    queryFn: () => enterpriseApi.getAccount(workspaceId, accountId as string),
    enabled: Boolean(accountId),
    refetchInterval: (q) =>
      (q.state.data?.commissions ?? []).some((c) => ACTIVE_STATES.has(c.state)) ? 10_000 : false,
  });

  return (
    <Sheet open={Boolean(accountId)} onOpenChange={onOpenChange}>
      <SheetContent className="w-full overflow-y-auto sm:max-w-2xl">
        <SheetHeader>
          <SheetTitle>{query.data?.name ?? "Account"}</SheetTitle>
          <SheetDescription>
            Evidence, qualification, demo commissions and history for this account.
          </SheetDescription>
        </SheetHeader>
        {accountId ? (
          <QueryState
            isPending={query.isPending}
            error={query.error}
            onRetry={() => void query.refetch()}
            label="account"
          >
            {() =>
              query.data ? (
                <AccountDetailView account={query.data} workspaceId={workspaceId} />
              ) : (
                <PageEmptyState title="Account not found" description="It may have been removed." />
              )
            }
          </QueryState>
        ) : null}
      </SheetContent>
    </Sheet>
  );
}

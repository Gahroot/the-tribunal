"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, ShieldAlert } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import {
  enterpriseApi,
  type EnterpriseSettings,
  type EnterpriseSettingsUpdate,
} from "@/lib/api/revenue-engine-enterprise";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { ConfirmAction } from "./enterprise-shared";
import { QueryState, TagInput } from "./shared";

type NumberKey =
  | "pilot_account_cap"
  | "daily_send_cap"
  | "max_concurrent_builds"
  | "max_concurrent_builds_per_account"
  | "max_build_attempts"
  | "build_timeout_minutes"
  | "demo_ttl_days"
  | "min_composite_score"
  | "monthly_budget_cents"
  | "account_budget_cents"
  | "commission_budget_cents"
  | "min_expected_contribution_cents";

const NUMBER_FIELDS: { key: NumberKey; label: string; cents?: boolean }[] = [
  { key: "pilot_account_cap", label: "Pilot account cap" },
  { key: "daily_send_cap", label: "Daily send cap" },
  { key: "max_concurrent_builds", label: "Max concurrent builds" },
  { key: "max_concurrent_builds_per_account", label: "Max builds per account" },
  { key: "max_build_attempts", label: "Max build attempts" },
  { key: "build_timeout_minutes", label: "Build timeout (minutes)" },
  { key: "demo_ttl_days", label: "Demo lifetime (days)" },
  { key: "min_composite_score", label: "Min composite score" },
  { key: "monthly_budget_cents", label: "Monthly budget (USD)", cents: true },
  { key: "account_budget_cents", label: "Per-account budget (USD)", cents: true },
  { key: "commission_budget_cents", label: "Per-build budget (USD)", cents: true },
  { key: "min_expected_contribution_cents", label: "Min expected contribution (USD)", cents: true },
];

type SenderForm = Required<NonNullable<EnterpriseSettings["sender"]>>;

const EMPTY_SENDER: SenderForm = {
  company_name: "",
  from_email: "",
  from_name: "",
  reply_to: null,
  website: "",
};

function SettingsForm({
  workspaceId,
  settings,
}: {
  workspaceId: string;
  settings: EnterpriseSettings;
}) {
  const queryClient = useQueryClient();
  const [numbers, setNumbers] = useState<Record<NumberKey, number>>(
    () =>
      Object.fromEntries(NUMBER_FIELDS.map((f) => [f.key, settings[f.key]])) as Record<
        NumberKey,
        number
      >,
  );
  const [allowlist, setAllowlist] = useState<string[]>(settings.test_recipient_allowlist ?? []);
  const [sender, setSender] = useState<SenderForm>({ ...EMPTY_SENDER, ...settings.sender });
  const [postal, setPostal] = useState(settings.postal_address ?? "");
  const [autoDeploy, setAutoDeploy] = useState(settings.auto_deploy_verified);

  const mutation = useMutation({
    mutationFn: (body: EnterpriseSettingsUpdate) => enterpriseApi.updateSettings(workspaceId, body),
    onSuccess: (data) => {
      queryClient.setQueryData(queryKeys.revenueEngine.enterprise.settings(workspaceId), data);
      toast.success("Enterprise settings saved");
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Could not save settings.")),
  });

  const save = () =>
    mutation.mutate({
      ...numbers,
      test_recipient_allowlist: allowlist,
      sender: { ...sender, reply_to: sender.reply_to?.trim() || null },
      postal_address: postal.trim() || null,
      auto_deploy_verified: autoDeploy,
    });

  const hasPostal = Boolean(settings.postal_address?.trim());

  return (
    <div className="space-y-4">
      {settings.global_kill_switch ? (
        <Alert variant="destructive">
          <ShieldAlert className="size-4" />
          <AlertTitle>Global kill switch is on</AlertTitle>
          <AlertDescription>
            Builds, deploys and sends are stopped for every workspace by server configuration.
          </AlertDescription>
        </Alert>
      ) : null}
      {!hasPostal ? (
        <Alert>
          <AlertTriangle className="size-4" />
          <AlertTitle>Real sends blocked until a postal address is set</AlertTitle>
          <AlertDescription>
            Commercial email must carry a physical postal address.
          </AlertDescription>
        </Alert>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Controls</CardTitle>
          <CardDescription>Safety switches apply immediately.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center justify-between gap-3">
            <div>
              <Label htmlFor="ea-global-kill">Global kill switch</Label>
              <p className="text-xs text-muted-foreground">
                Set by server configuration; read-only here.
              </p>
            </div>
            <Switch id="ea-global-kill" checked={settings.global_kill_switch} disabled />
          </div>
          <div className="flex items-center justify-between gap-3">
            <div>
              <Label htmlFor="ea-kill">Workspace kill switch</Label>
              <p className="text-xs text-muted-foreground">
                Stops all enterprise builds, deploys and sends.
              </p>
            </div>
            <Switch
              id="ea-kill"
              checked={settings.kill_switch}
              disabled={mutation.isPending}
              onCheckedChange={(checked) => mutation.mutate({ kill_switch: checked })}
            />
          </div>
          <div className="flex items-center justify-between gap-3">
            <Label htmlFor="ea-enabled">Enterprise acquisition enabled</Label>
            <Switch
              id="ea-enabled"
              checked={settings.enabled}
              disabled={mutation.isPending}
              onCheckedChange={(checked) => mutation.mutate({ enabled: checked })}
            />
          </div>
          <div className="flex items-center justify-between gap-3">
            <Label htmlFor="ea-paused">Paused</Label>
            <Switch
              id="ea-paused"
              checked={settings.paused}
              disabled={mutation.isPending}
              onCheckedChange={(checked) => mutation.mutate({ paused: checked })}
            />
          </div>
          <div className="space-y-2 rounded-lg border border-destructive/50 p-3">
            <div className="flex items-center justify-between gap-3">
              <div>
                <Label htmlFor="ea-outreach-live" className="text-destructive">
                  Outreach live (real prospects)
                </Label>
                <p className="text-xs text-muted-foreground">
                  Off: emails only go to the test-recipient allowlist. On: real prospects receive
                  email.
                </p>
              </div>
              <ConfirmAction
                title="Send to real prospects?"
                description="Outreach will go to real people at real firms, subject to caps and approvals. Make sure the sender identity and postal address are correct."
                confirmLabel="Turn outreach live"
                destructive
                pending={mutation.isPending}
                onConfirm={() => mutation.mutateAsync({ outreach_live: true })}
                trigger={(open) => (
                  <Switch
                    id="ea-outreach-live"
                    checked={settings.outreach_live}
                    disabled={mutation.isPending}
                    onCheckedChange={(checked) =>
                      checked ? open() : mutation.mutate({ outreach_live: false })
                    }
                  />
                )}
              />
            </div>
            {settings.outreach_live ? (
              <p className="text-xs font-medium text-destructive" role="status">
                Live: real prospects can receive email.
              </p>
            ) : null}
          </div>
          <div className="flex items-center justify-between gap-3">
            <Label htmlFor="ea-auto-deploy">Auto-deploy verified demos</Label>
            <Switch id="ea-auto-deploy" checked={autoDeploy} onCheckedChange={setAutoDeploy} />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Caps & budgets</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {NUMBER_FIELDS.map((field) => (
            <div key={field.key} className="space-y-1">
              <Label htmlFor={`ea-${field.key}`}>{field.label}</Label>
              <Input
                id={`ea-${field.key}`}
                type="number"
                min={0}
                step={field.cents ? "0.01" : "1"}
                value={field.cents ? numbers[field.key] / 100 : numbers[field.key]}
                onChange={(event) => {
                  const value = Number(event.target.value);
                  setNumbers((prev) => ({
                    ...prev,
                    [field.key]: field.cents ? Math.round(value * 100) : value,
                  }));
                }}
              />
            </div>
          ))}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Recipients & sender</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-2">
          <div className="space-y-1 sm:col-span-2">
            <Label htmlFor="ea-allowlist">Test-recipient allowlist</Label>
            <TagInput
              id="ea-allowlist"
              value={allowlist}
              onChange={setAllowlist}
              placeholder="name@yourcompany.com, press Enter"
            />
          </div>
          {(
            [
              ["from_name", "From name", "text"],
              ["from_email", "From email", "email"],
              ["reply_to", "Reply-to", "email"],
              ["company_name", "Company name", "text"],
              ["website", "Website", "url"],
            ] as const
          ).map(([key, label, type]) => (
            <div key={key} className="space-y-1">
              <Label htmlFor={`ea-sender-${key}`}>{label}</Label>
              <Input
                id={`ea-sender-${key}`}
                type={type}
                value={sender[key] ?? ""}
                onChange={(event) => setSender((prev) => ({ ...prev, [key]: event.target.value }))}
              />
            </div>
          ))}
          <div className="space-y-1 sm:col-span-2">
            <Label htmlFor="ea-postal">Postal address</Label>
            <Textarea
              id="ea-postal"
              value={postal}
              onChange={(event) => setPostal(event.target.value)}
              aria-describedby={!postal.trim() ? "ea-postal-warning" : undefined}
            />
            {!postal.trim() ? (
              <p id="ea-postal-warning" className="text-xs text-destructive">
                Real sends blocked until a postal address is set.
              </p>
            ) : null}
          </div>
        </CardContent>
      </Card>

      <div className="flex justify-end">
        <Button onClick={save} disabled={mutation.isPending}>
          {mutation.isPending ? "Saving…" : "Save settings"}
        </Button>
      </div>
    </div>
  );
}

export function EnterpriseSettingsPanel({ workspaceId }: { workspaceId: string }) {
  const query = useQuery({
    queryKey: queryKeys.revenueEngine.enterprise.settings(workspaceId),
    queryFn: () => enterpriseApi.getSettings(workspaceId),
  });
  return (
    <QueryState
      isPending={query.isPending}
      error={query.error}
      onRetry={() => void query.refetch()}
      label="enterprise settings"
    >
      {() => (query.data ? <SettingsForm workspaceId={workspaceId} settings={query.data} /> : null)}
    </QueryState>
  );
}

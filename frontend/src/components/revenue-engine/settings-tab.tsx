"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import {
  revenueEngineApi,
  type RevenueEngineSettings,
  type RevenueEngineSettingsResponse,
} from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { QueryState } from "./shared";

type BoolKey = {
  [K in keyof RevenueEngineSettings]: RevenueEngineSettings[K] extends boolean ? K : never;
}[keyof RevenueEngineSettings];
type NumberKey = {
  [K in keyof RevenueEngineSettings]: RevenueEngineSettings[K] extends number ? K : never;
}[keyof RevenueEngineSettings];

const STAGE_TOGGLES: { key: BoolKey; label: string }[] = [
  { key: "prospecting_enabled", label: "Prospecting (Apollo sourcing)" },
  { key: "research_enabled", label: "Research" },
  { key: "outreach_enabled", label: "Outreach" },
  { key: "replies_enabled", label: "Reply handling" },
  { key: "deals_enabled", label: "Deal management" },
  { key: "optimization_enabled", label: "Optimization" },
  { key: "auto_apply_optimizations", label: "Auto-apply ICP weight optimizations" },
];

const NUMBER_FIELDS: { key: NumberKey; label: string; help?: string }[] = [
  { key: "daily_email_cap", label: "Daily email cap" },
  { key: "daily_enrich_credit_cap", label: "Daily Apollo credit cap" },
  { key: "prospecting_interval_minutes", label: "Prospecting interval (minutes)" },
  { key: "apollo_credit_cost_cents", label: "Apollo credit cost (cents)" },
  { key: "llm_call_cost_cents", label: "LLM call cost (cents)" },
  {
    key: "high_value_deal_threshold",
    label: "High-value deal threshold ($)",
    help: "Deals at or above this always need approval.",
  },
  { key: "stall_after_days", label: "Flag deals stalled after (days)" },
];

function toSettings(response: RevenueEngineSettingsResponse): RevenueEngineSettings {
  // autonomous_active is derived server-side; never send it back.
  const { autonomous_active, ...settings } = response;
  void autonomous_active;
  return settings;
}

function nullable(value: string): string | null {
  return value.trim() ? value.trim() : null;
}

function SettingsForm({
  workspaceId,
  initial,
}: {
  workspaceId: string;
  initial: RevenueEngineSettingsResponse;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState<RevenueEngineSettings>(() => toSettings(initial));
  const set = <K extends keyof RevenueEngineSettings>(key: K, value: RevenueEngineSettings[K]) =>
    setForm((prev) => ({ ...prev, [key]: value }));

  const save = useMutation({
    mutationFn: () => revenueEngineApi.updateSettings(workspaceId, form),
    onSuccess: (data) => {
      queryClient.setQueryData(queryKeys.revenueEngine.settings(workspaceId), data);
      void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.status(workspaceId) });
      toast.success("Revenue engine settings saved");
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Couldn't save settings")),
  });

  const autonomous = form.outreach_mode === "autonomous";

  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate();
      }}
    >
      <Card>
        <CardHeader>
          <CardTitle className="text-base">Engine & autonomy</CardTitle>
          <CardDescription>
            While approval is required, every email, reply and booking waits in Approvals.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center gap-2">
            <Switch
              id="re-enabled"
              checked={form.enabled}
              onCheckedChange={(checked) => set("enabled", checked)}
            />
            <Label htmlFor="re-enabled">Engine enabled</Label>
          </div>
          <div className="flex items-center gap-2">
            <Switch
              id="re-validated"
              checked={form.validated}
              onCheckedChange={(checked) => {
                set("validated", checked);
                if (!checked) set("outreach_mode", "approval_required");
              }}
            />
            <Label htmlFor="re-validated">
              Validated — I have reviewed the engine&apos;s drafts and trust it to send
            </Label>
          </div>
          <RadioGroup
            value={form.outreach_mode}
            onValueChange={(value) =>
              set("outreach_mode", value === "autonomous" ? "autonomous" : "approval_required")
            }
          >
            <div className="flex items-center gap-2">
              <RadioGroupItem id="mode-approval" value="approval_required" />
              <Label htmlFor="mode-approval">Approval required (recommended)</Label>
            </div>
            <div className="flex items-center gap-2">
              <RadioGroupItem id="mode-auto" value="autonomous" disabled={!form.validated} />
              <Label htmlFor="mode-auto" className={form.validated ? "" : "text-muted-foreground"}>
                Autonomous
              </Label>
            </div>
            {!form.validated ? (
              <p className="text-xs text-muted-foreground">
                Autonomous mode unlocks after you check &quot;Validated&quot; above.
              </p>
            ) : null}
          </RadioGroup>
          {autonomous ? (
            <Alert variant="destructive">
              <AlertTriangle className="size-4" />
              <AlertTitle>Autonomous mode sends real emails without review</AlertTitle>
              <AlertDescription>
                Outreach and replies go to real prospects immediately. Proposals and deals above the
                high-value threshold still require approval.
              </AlertDescription>
            </Alert>
          ) : null}
          <div className="grid gap-2 sm:grid-cols-2">
            {STAGE_TOGGLES.map((toggle) => (
              <div key={toggle.key} className="flex items-center gap-2">
                <Switch
                  id={`re-${toggle.key}`}
                  checked={form[toggle.key]}
                  onCheckedChange={(checked) => set(toggle.key, checked)}
                />
                <Label htmlFor={`re-${toggle.key}`}>{toggle.label}</Label>
              </div>
            ))}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Limits & costs</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {NUMBER_FIELDS.map((field) => (
            <div key={field.key} className="space-y-1">
              <Label htmlFor={`re-${field.key}`}>{field.label}</Label>
              <Input
                id={`re-${field.key}`}
                type="number"
                min={0}
                value={form[field.key]}
                onChange={(event) => set(field.key, Number(event.target.value))}
              />
              {field.help ? <p className="text-xs text-muted-foreground">{field.help}</p> : null}
            </div>
          ))}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Sender & booking</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-4 sm:grid-cols-2">
          <div className="space-y-1">
            <Label htmlFor="re-from-name">From name</Label>
            <Input
              id="re-from-name"
              value={form.sender.from_name ?? ""}
              onChange={(event) =>
                set("sender", { ...form.sender, from_name: nullable(event.target.value) })
              }
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="re-from-email">From email</Label>
            <Input
              id="re-from-email"
              type="email"
              value={form.sender.from_email ?? ""}
              onChange={(event) =>
                set("sender", { ...form.sender, from_email: nullable(event.target.value) })
              }
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="re-reply-to">Reply-to address</Label>
            <Input
              id="re-reply-to"
              type="email"
              value={form.sender.reply_to ?? ""}
              onChange={(event) =>
                set("sender", { ...form.sender, reply_to: nullable(event.target.value) })
              }
            />
            <p className="text-xs text-muted-foreground">
              Must accept plus-addressing so replies can be matched to prospects.
            </p>
          </div>
          <div className="space-y-1">
            <Label htmlFor="re-calcom">Cal.com event type ID</Label>
            <Input
              id="re-calcom"
              value={form.booking.calcom_event_type_id ?? ""}
              onChange={(event) =>
                set("booking", {
                  ...form.booking,
                  calcom_event_type_id: nullable(event.target.value),
                })
              }
            />
          </div>
          <div className="space-y-1 sm:col-span-2">
            <Label htmlFor="re-booking-url">Booking URL</Label>
            <Input
              id="re-booking-url"
              type="url"
              value={form.booking.booking_url ?? ""}
              onChange={(event) =>
                set("booking", { ...form.booking, booking_url: nullable(event.target.value) })
              }
            />
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Compliance footer</CardTitle>
          <CardDescription>
            Commercial email law (e.g. CAN-SPAM) requires your company name and a valid physical
            postal address in every outreach email footer, next to the unsubscribe link.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-4">
          <div className="space-y-1">
            <Label htmlFor="re-company">Company name</Label>
            <Input
              id="re-company"
              value={form.company_name ?? ""}
              onChange={(event) => set("company_name", nullable(event.target.value))}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="re-address">Physical address</Label>
            <Textarea
              id="re-address"
              value={form.physical_address ?? ""}
              onChange={(event) => set("physical_address", nullable(event.target.value))}
            />
          </div>
        </CardContent>
      </Card>

      <div className="flex justify-end">
        <Button type="submit" disabled={save.isPending}>
          Save settings
        </Button>
      </div>
    </form>
  );
}

export function SettingsTab({ workspaceId }: { workspaceId: string }) {
  const settings = useQuery({
    queryKey: queryKeys.revenueEngine.settings(workspaceId),
    queryFn: () => revenueEngineApi.getSettings(workspaceId),
  });
  return (
    <QueryState
      isPending={settings.isPending}
      error={settings.error}
      onRetry={() => void settings.refetch()}
      label="engine settings"
    >
      {() =>
        settings.data ? <SettingsForm workspaceId={workspaceId} initial={settings.data} /> : null
      }
    </QueryState>
  );
}

"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Play, Plus } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { PageEmptyState } from "@/components/ui/page-state";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import {
  revenueEngineApi,
  type Icp,
  type IcpUpdateRequest,
  type ProspectingRunResult,
} from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { QueryState, TagInput, asStringArray, formatDateTime, humanize } from "./shared";

const PRESET_KEY = "investment_fund_managers";

const FILTER_FIELDS = [
  { key: "person_titles", label: "Titles" },
  { key: "person_seniorities", label: "Seniorities" },
  { key: "person_locations", label: "Locations" },
  { key: "q_organization_keyword_tags", label: "Company keyword tags" },
  { key: "organization_num_employees_ranges", label: "Employee ranges (e.g. 11,50)" },
] as const;

function summarizeObject(value: Record<string, unknown>): string {
  const entries = Object.entries(value);
  if (entries.length === 0) return "—";
  return entries
    .map(
      ([key, val]) =>
        `${humanize(key)}: ${typeof val === "object" ? JSON.stringify(val) : String(val)}`,
    )
    .join(" · ");
}

function CreateFromPresetDialog({
  workspaceId,
  open,
  onOpenChange,
}: {
  workspaceId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [valueProp, setValueProp] = useState("");
  const create = useMutation({
    mutationFn: () =>
      revenueEngineApi.createIcpFromPreset(workspaceId, {
        preset: PRESET_KEY,
        value_proposition: valueProp.trim() || undefined,
      }),
    onSuccess: () => {
      toast.success("ICP created");
      setValueProp("");
      onOpenChange(false);
      void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.all(workspaceId) });
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Couldn't create ICP")),
  });

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>New ICP: Investment Fund Managers</DialogTitle>
          <DialogDescription>
            Decision-makers at hedge funds, PE, VC, asset managers and family offices. You can edit
            the filters afterwards.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-2">
          <Label htmlFor="icp-value-prop">Value proposition (optional)</Label>
          <Textarea
            id="icp-value-prop"
            value={valueProp}
            onChange={(event) => setValueProp(event.target.value)}
            placeholder="What you offer these buyers, in one or two sentences."
          />
        </div>
        <DialogFooter>
          <Button onClick={() => create.mutate()} disabled={create.isPending}>
            Create ICP
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function EditIcpDialog({
  workspaceId,
  icp,
  onClose,
}: {
  workspaceId: string;
  icp: Icp;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [form, setForm] = useState(() => ({
    name: icp.name,
    value_proposition: icp.value_proposition ?? "",
    min_fit_score: icp.min_fit_score,
    daily_prospect_cap: icp.daily_prospect_cap,
    is_active: icp.is_active,
    filters: Object.fromEntries(
      FILTER_FIELDS.map((field) => [field.key, asStringArray(icp.apollo_filters[field.key])]),
    ) as Record<string, string[]>,
  }));

  const save = useMutation({
    mutationFn: () => {
      const body: IcpUpdateRequest = {
        name: form.name.trim(),
        value_proposition: form.value_proposition.trim() || null,
        min_fit_score: form.min_fit_score,
        daily_prospect_cap: form.daily_prospect_cap,
        is_active: form.is_active,
        // Keep non-edited filter keys (e.g. include_similar_titles) intact.
        apollo_filters: { ...icp.apollo_filters, ...form.filters },
      };
      return revenueEngineApi.updateIcp(workspaceId, icp.id, body);
    },
    onSuccess: () => {
      toast.success("ICP saved");
      void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.icps(workspaceId) });
      onClose();
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Couldn't save ICP")),
  });

  return (
    <Dialog open onOpenChange={(open) => (open ? undefined : onClose())}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Edit ICP</DialogTitle>
          <DialogDescription>Targeting and limits for Apollo prospecting.</DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-2">
            <Label htmlFor="icp-name">Name</Label>
            <Input
              id="icp-name"
              value={form.name}
              onChange={(event) => setForm({ ...form, name: event.target.value })}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="icp-vp">Value proposition</Label>
            <Textarea
              id="icp-vp"
              value={form.value_proposition}
              onChange={(event) => setForm({ ...form, value_proposition: event.target.value })}
            />
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor="icp-min-fit">Minimum fit score (0–100)</Label>
              <Input
                id="icp-min-fit"
                type="number"
                min={0}
                max={100}
                value={form.min_fit_score}
                onChange={(event) =>
                  setForm({ ...form, min_fit_score: Number(event.target.value) })
                }
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="icp-cap">Daily prospect cap</Label>
              <Input
                id="icp-cap"
                type="number"
                min={0}
                max={1000}
                value={form.daily_prospect_cap}
                onChange={(event) =>
                  setForm({ ...form, daily_prospect_cap: Number(event.target.value) })
                }
              />
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Switch
              id="icp-active"
              checked={form.is_active}
              onCheckedChange={(checked) => setForm({ ...form, is_active: checked })}
            />
            <Label htmlFor="icp-active">Active</Label>
          </div>
          {FILTER_FIELDS.map((field) => (
            <div key={field.key} className="space-y-2">
              <Label htmlFor={`icp-${field.key}`}>{field.label}</Label>
              <TagInput
                id={`icp-${field.key}`}
                value={form.filters[field.key] ?? []}
                onChange={(next) =>
                  setForm({ ...form, filters: { ...form.filters, [field.key]: next } })
                }
              />
            </div>
          ))}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button onClick={() => save.mutate()} disabled={save.isPending || !form.name.trim()}>
            Save
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function RunResult({ result }: { result: ProspectingRunResult | undefined }) {
  if (!result) return null;
  const fields: [string, number | string][] = [
    ["Searched", result.searched],
    ["Already known", result.already_known],
    ["Skipped (low fit)", result.skipped_low_fit],
    ["Enriched", result.enriched],
    ["Created", result.created],
    ["Merged", result.merged],
    ["Suppressed", result.suppressed],
    ["Credits used", `${result.credits_used} / ${result.budget}`],
  ];
  return (
    <div className="flex flex-wrap gap-1 rounded-md bg-muted p-2 text-xs">
      {fields.map(([label, value]) => (
        <Badge key={label} variant="outline">
          {label}: {value}
        </Badge>
      ))}
      {result.exhausted ? <Badge variant="secondary">Search exhausted</Badge> : null}
    </div>
  );
}

export function IcpsTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const [createOpen, setCreateOpen] = useState(false);
  const [editing, setEditing] = useState<Icp | null>(null);
  const [results, setResults] = useState<Record<string, ProspectingRunResult>>({});

  const icps = useQuery({
    queryKey: queryKeys.revenueEngine.icps(workspaceId),
    queryFn: () => revenueEngineApi.listIcps(workspaceId),
  });

  const run = useMutation({
    mutationFn: (icpId: string) => revenueEngineApi.runIcp(workspaceId, icpId),
    onSuccess: (result, icpId) => {
      setResults((prev) => ({ ...prev, [icpId]: result }));
      toast.success(`Prospecting run: ${result.created} new prospects`);
      void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.all(workspaceId) });
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Prospecting run failed")),
  });

  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <Button onClick={() => setCreateOpen(true)}>
          <Plus className="size-4" /> Investment Fund Managers ICP
        </Button>
      </div>
      <QueryState
        isPending={icps.isPending}
        error={icps.error}
        onRetry={() => void icps.refetch()}
        label="ICPs"
      >
        {() =>
          !icps.data || icps.data.length === 0 ? (
            <PageEmptyState
              title="No ICPs yet"
              description="An ideal customer profile tells the engine who to source from Apollo."
            />
          ) : (
            <div className="grid gap-4 lg:grid-cols-2">
              {icps.data.map((icp) => (
                <Card key={icp.id}>
                  <CardHeader>
                    <CardTitle className="flex items-center gap-2 text-base">
                      {icp.name}
                      <Badge variant={icp.is_active ? "default" : "outline"}>
                        {icp.is_active ? "Active" : "Paused"}
                      </Badge>
                    </CardTitle>
                    <CardDescription>
                      {icp.value_proposition || icp.description || "No value proposition yet."}
                    </CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-3 text-sm">
                    <div className="grid grid-cols-2 gap-2">
                      <span className="text-muted-foreground">Min fit</span>
                      <span>{icp.min_fit_score}</span>
                      <span className="text-muted-foreground">Daily cap</span>
                      <span>{icp.daily_prospect_cap}</span>
                      <span className="text-muted-foreground">Last run</span>
                      <span>{formatDateTime(icp.last_run_at)}</span>
                      <span className="text-muted-foreground">Cursor</span>
                      <span className="break-all">{summarizeObject(icp.search_cursor)}</span>
                      <span className="text-muted-foreground">Optimization</span>
                      <span className="break-all">{summarizeObject(icp.optimization_state)}</span>
                    </div>
                    <RunResult result={results[icp.id]} />
                    <div className="flex gap-2">
                      <Button size="sm" variant="outline" onClick={() => setEditing(icp)}>
                        <Pencil className="size-4" /> Edit
                      </Button>
                      <Button
                        size="sm"
                        onClick={() => run.mutate(icp.id)}
                        disabled={run.isPending && run.variables === icp.id}
                      >
                        <Play className="size-4" /> Run now
                      </Button>
                    </div>
                  </CardContent>
                </Card>
              ))}
            </div>
          )
        }
      </QueryState>
      <CreateFromPresetDialog
        workspaceId={workspaceId}
        open={createOpen}
        onOpenChange={setCreateOpen}
      />
      {editing ? (
        <EditIcpDialog
          key={editing.id}
          workspaceId={workspaceId}
          icp={editing}
          onClose={() => setEditing(null)}
        />
      ) : null}
    </div>
  );
}

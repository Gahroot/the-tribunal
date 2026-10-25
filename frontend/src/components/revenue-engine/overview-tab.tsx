"use client";

import { useQuery } from "@tanstack/react-query";
import { CheckCircle2, CircleAlert, XCircle } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  revenueEngineApi,
  type RevenueEngineMetrics,
  type RevenueEngineStatus,
} from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { POLL_60S } from "@/lib/query-options";

import { QueryState, formatCents, formatMoney, formatRate, humanize } from "./shared";

export function ConnectionRow({ label, ok }: { label: string; ok: boolean }) {
  return (
    <div className="flex items-center justify-between text-sm">
      <span>{label}</span>
      {ok ? (
        <span className="flex items-center gap-1 text-emerald-600">
          <CheckCircle2 className="size-4" /> Connected
        </span>
      ) : (
        <span className="flex items-center gap-1 text-muted-foreground">
          <XCircle className="size-4" /> Not connected
        </span>
      )}
    </div>
  );
}

function StatusCard({ status }: { status: RevenueEngineStatus }) {
  return (
    <div className="grid gap-4 md:grid-cols-3">
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            Engine
            <Badge variant={status.enabled ? "default" : "outline"}>
              {status.enabled ? "Enabled" : "Disabled"}
            </Badge>
            <Badge variant={status.autonomous_active ? "destructive" : "secondary"}>
              {status.autonomous_active ? "Autonomous" : "Approval required"}
            </Badge>
          </CardTitle>
          <CardDescription>
            {status.active_icps} active ICP{status.active_icps === 1 ? "" : "s"}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          <ConnectionRow label="Apollo" ok={status.apollo_connected} />
          <ConnectionRow label="Resend" ok={status.resend_connected} />
          <ConnectionRow label="Cal.com" ok={status.calcom_connected} />
          <Button asChild variant="link" className="h-auto px-0">
            <Link href="/settings?tab=integrations">Manage integrations</Link>
          </Button>
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle className="text-base">Setup checklist</CardTitle>
          <CardDescription>
            {status.setup_gaps.length === 0
              ? "Everything required is configured."
              : "Resolve these before the engine can run end to end."}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          {status.setup_gaps.map((gap) => (
            <div key={gap} className="flex items-start gap-2 text-sm">
              <CircleAlert className="mt-0.5 size-4 shrink-0 text-amber-600" />
              <span>{gap}</span>
            </div>
          ))}
          {status.setup_gaps.length > 0 ? (
            <Button asChild size="sm" variant="outline">
              <Link href="/settings?tab=integrations">Open Settings → Integrations</Link>
            </Button>
          ) : null}
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle className="text-base">Approvals</CardTitle>
          <CardDescription>Engine actions waiting for a human.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <p className="text-3xl font-semibold">{status.pending_approvals}</p>
          <Button asChild size="sm">
            <Link href="/pending-actions">Review approvals</Link>
          </Button>
          <div className="flex flex-wrap gap-1">
            {Object.entries(status.prospects_by_status)
              .sort(([a], [b]) => a.localeCompare(b))
              .map(([key, count]) => (
                <Badge key={key} variant="outline">
                  {humanize(key)}: {count}
                </Badge>
              ))}
          </div>
        </CardContent>
      </Card>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-lg border bg-card p-3">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="text-lg font-semibold">{value}</p>
    </div>
  );
}

export function FunnelBars({ metrics }: { metrics: RevenueEngineMetrics }) {
  const steps = [
    { label: "Sourced", value: metrics.funnel.sourced },
    { label: "Emails sent", value: metrics.funnel.emails_sent },
    { label: "Replies", value: metrics.funnel.replies },
    { label: "Meetings", value: metrics.funnel.meetings_booked },
    { label: "Deals won", value: metrics.funnel.deals_won },
  ];
  const max = Math.max(1, ...steps.map((step) => step.value));
  return (
    <div className="space-y-2" data-testid="funnel">
      {steps.map((step) => (
        <div key={step.label} className="flex items-center gap-3 text-sm">
          <span className="w-28 shrink-0 text-muted-foreground">{step.label}</span>
          <div className="h-5 flex-1 rounded bg-muted">
            <div
              className="h-5 rounded bg-primary"
              style={{ width: `${(step.value / max) * 100}%` }}
            />
          </div>
          <span className="w-12 text-right font-medium tabular-nums">{step.value}</span>
        </div>
      ))}
    </div>
  );
}

function Timeseries({ metrics }: { metrics: RevenueEngineMetrics }) {
  const max = Math.max(
    1,
    ...metrics.timeseries.map((row) => Math.max(row.sourced, row.emails_sent, row.replies)),
  );
  if (metrics.timeseries.length === 0) {
    return <p className="text-sm text-muted-foreground">No activity in this window yet.</p>;
  }
  return (
    <div>
      <div className="flex h-32 items-end gap-0.5">
        {metrics.timeseries.map((row) => (
          <div
            key={row.date}
            className="flex flex-1 items-end gap-px"
            title={`${row.date}: ${row.sourced} sourced, ${row.emails_sent} sent, ${row.replies} replies, ${row.meetings_booked} meetings`}
          >
            <div
              className="flex-1 bg-primary/30"
              style={{ height: `${(row.sourced / max) * 100}%` }}
            />
            <div
              className="flex-1 bg-primary"
              style={{ height: `${(row.emails_sent / max) * 100}%` }}
            />
            <div
              className="flex-1 bg-emerald-500"
              style={{ height: `${(row.replies / max) * 100}%` }}
            />
          </div>
        ))}
      </div>
      <div className="mt-2 flex gap-4 text-xs text-muted-foreground">
        <span className="flex items-center gap-1">
          <span className="size-2 bg-primary/30" />
          Sourced
        </span>
        <span className="flex items-center gap-1">
          <span className="size-2 bg-primary" />
          Emails sent
        </span>
        <span className="flex items-center gap-1">
          <span className="size-2 bg-emerald-500" />
          Replies
        </span>
      </div>
    </div>
  );
}

function MetricsView({ metrics }: { metrics: RevenueEngineMetrics }) {
  return (
    <div className="space-y-4">
      <div className="grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Funnel</CardTitle>
          </CardHeader>
          <CardContent>
            <FunnelBars metrics={metrics} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle className="text-base">Daily activity</CardTitle>
          </CardHeader>
          <CardContent>
            <Timeseries metrics={metrics} />
          </CardContent>
        </Card>
      </div>
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-6">
        <Stat label="Reply rate" value={formatRate(metrics.rates.reply_rate)} />
        <Stat label="Positive reply rate" value={formatRate(metrics.rates.positive_reply_rate)} />
        <Stat label="Meeting rate" value={formatRate(metrics.rates.meeting_rate)} />
        <Stat label="Win rate" value={formatRate(metrics.rates.win_rate)} />
        <Stat label="Pipeline value" value={formatMoney(metrics.pipeline_value)} />
        <Stat label="Closed revenue" value={formatMoney(metrics.closed_revenue)} />
        <Stat label="Total cost" value={formatCents(metrics.total_cost_cents)} />
        <Stat label="Cost per meeting" value={formatCents(metrics.cost_per_meeting_cents)} />
        <Stat label="Acquisition cost" value={formatCents(metrics.acquisition_cost_cents)} />
        <Stat label="ROI" value={metrics.roi === null ? "—" : `${metrics.roi.toFixed(1)}×`} />
      </div>
      <Card>
        <CardHeader>
          <CardTitle className="text-base">By ICP</CardTitle>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>ICP</TableHead>
                <TableHead className="text-right">Sourced</TableHead>
                <TableHead className="text-right">Sent</TableHead>
                <TableHead className="text-right">Replies</TableHead>
                <TableHead className="text-right">Meetings</TableHead>
                <TableHead className="text-right">Won</TableHead>
                <TableHead className="text-right">Revenue</TableHead>
                <TableHead className="text-right">Cost</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {metrics.by_icp.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={8} className="text-center text-muted-foreground">
                    No ICP activity yet.
                  </TableCell>
                </TableRow>
              ) : (
                metrics.by_icp.map((row) => (
                  <TableRow key={row.icp_id ?? row.name}>
                    <TableCell>{row.name}</TableCell>
                    <TableCell className="text-right">{row.sourced}</TableCell>
                    <TableCell className="text-right">{row.emails_sent}</TableCell>
                    <TableCell className="text-right">{row.replies}</TableCell>
                    <TableCell className="text-right">{row.meetings_booked}</TableCell>
                    <TableCell className="text-right">{row.deals_won}</TableCell>
                    <TableCell className="text-right">{formatMoney(row.revenue)}</TableCell>
                    <TableCell className="text-right">{formatCents(row.cost_cents)}</TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}

export function OverviewTab({ workspaceId }: { workspaceId: string }) {
  const [days, setDays] = useState("30");
  const status = useQuery({
    queryKey: queryKeys.revenueEngine.status(workspaceId),
    queryFn: () => revenueEngineApi.getStatus(workspaceId),
    ...POLL_60S,
  });
  const metrics = useQuery({
    queryKey: queryKeys.revenueEngine.metrics(workspaceId, { days }),
    queryFn: () => revenueEngineApi.getMetrics(workspaceId, Number(days)),
  });

  return (
    <div className="space-y-6">
      <QueryState
        isPending={status.isPending}
        error={status.error}
        onRetry={() => void status.refetch()}
        label="engine status"
      >
        {() => (status.data ? <StatusCard status={status.data} /> : null)}
      </QueryState>
      <div className="flex items-center justify-between">
        <h2 className="text-lg font-semibold">Performance</h2>
        <Select value={days} onValueChange={setDays}>
          <SelectTrigger className="w-36" aria-label="Metrics window">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="7">Last 7 days</SelectItem>
            <SelectItem value="30">Last 30 days</SelectItem>
            <SelectItem value="90">Last 90 days</SelectItem>
          </SelectContent>
        </Select>
      </div>
      <QueryState
        isPending={metrics.isPending}
        error={metrics.error}
        onRetry={() => void metrics.refetch()}
        label="metrics"
      >
        {() => (metrics.data ? <MetricsView metrics={metrics.data} /> : null)}
      </QueryState>
    </div>
  );
}

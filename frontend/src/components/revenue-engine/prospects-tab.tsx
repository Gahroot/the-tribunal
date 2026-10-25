"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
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
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { revenueEngineApi, type ProspectDetail } from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { FitBadge, QueryState, formatDateTime, humanize } from "./shared";

const ALL = "all";
const PAGE_SIZE = 25;
const STATUSES = [
  "new",
  "enriched",
  "queued",
  "contacted",
  "replied",
  "qualified",
  "converted",
  "suppressed",
];

function ListSection({ title, items }: { title: string; items: string[] | undefined }) {
  if (!items || items.length === 0) return null;
  return (
    <div className="space-y-1">
      <h4 className="text-sm font-medium">{title}</h4>
      <ul className="list-disc space-y-0.5 pl-5 text-sm text-muted-foreground">
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </div>
  );
}

function ProspectDetailView({ prospect }: { prospect: ProspectDetail }) {
  const research = prospect.research ?? {};
  return (
    <div className="space-y-5 px-4 pb-6">
      <div className="grid grid-cols-2 gap-2 text-sm">
        <span className="text-muted-foreground">Email</span>
        <span className="break-all">{prospect.email ?? "—"}</span>
        <span className="text-muted-foreground">Status</span>
        <span>{humanize(prospect.status)}</span>
        <span className="text-muted-foreground">Fit</span>
        <span>
          <FitBadge score={prospect.fit_score} />
        </span>
        <span className="text-muted-foreground">Location</span>
        <span>{prospect.location_label ?? "—"}</span>
        <span className="text-muted-foreground">Enrollment</span>
        <span>
          {humanize(prospect.enrollment_status)}
          {prospect.current_step !== null ? ` · step ${prospect.current_step + 1}` : ""}
        </span>
      </div>
      <div className="flex flex-wrap gap-3 text-sm">
        {prospect.linkedin_url ? (
          <a className="underline" href={prospect.linkedin_url} target="_blank" rel="noreferrer">
            LinkedIn
          </a>
        ) : null}
        {prospect.website_url ? (
          <a className="underline" href={prospect.website_url} target="_blank" rel="noreferrer">
            Website
          </a>
        ) : null}
      </div>
      <ListSection title="Why they fit" items={prospect.fit_reasons} />

      <div className="space-y-3 rounded-lg border p-3">
        <h3 className="font-medium">
          Research brief
          {typeof research.confidence === "number" ? (
            <Badge variant="outline" className="ml-2">
              {research.confidence}% confidence
            </Badge>
          ) : null}
        </h3>
        {research.summary ? (
          <p className="text-sm">{research.summary}</p>
        ) : (
          <p className="text-sm text-muted-foreground">Not researched yet.</p>
        )}
        <ListSection title="Business needs" items={research.business_needs} />
        {research.buying_signals && research.buying_signals.length > 0 ? (
          <div className="space-y-1">
            <h4 className="text-sm font-medium">Buying signals</h4>
            <ul className="space-y-0.5 text-sm text-muted-foreground">
              {research.buying_signals.map((signal, index) => (
                <li key={`${signal.type ?? "signal"}-${index}`}>
                  <Badge variant="outline" className="mr-1">
                    {humanize(signal.type)}
                    {signal.strength !== undefined ? ` · ${signal.strength}` : ""}
                  </Badge>
                  {signal.detail}
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        <ListSection title="Personalization angles" items={research.personalization_angles} />
        <ListSection title="Talking points" items={research.talking_points} />
        <ListSection title="Risk flags" items={research.risk_flags} />
        {research.recommended_offer_angle ? (
          <p className="text-sm">
            <span className="font-medium">Offer angle: </span>
            {research.recommended_offer_angle}
          </p>
        ) : null}
      </div>

      {prospect.signals.length > 0 ? (
        <div className="space-y-1">
          <h3 className="font-medium">Signals</h3>
          {prospect.signals.map((signal, index) => (
            <div key={`${signal.signal_type}-${index}`} className="text-sm">
              <Badge variant="secondary" className="mr-1">
                {humanize(signal.signal_type)}
              </Badge>
              {signal.source ?? ""} {signal.strength !== null ? `· ${signal.strength}` : ""}
            </div>
          ))}
        </div>
      ) : null}

      <div className="space-y-2">
        <h3 className="font-medium">Emails</h3>
        {prospect.attempts.length === 0 ? (
          <p className="text-sm text-muted-foreground">No emails drafted yet.</p>
        ) : (
          prospect.attempts.map((attempt) => (
            <div
              key={`${attempt.step_index}-${attempt.channel}`}
              className="rounded border p-2 text-sm"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="font-medium">
                  Step {attempt.step_index + 1}: {attempt.rendered_subject ?? "(no subject)"}
                </span>
                <Badge variant="outline">{humanize(attempt.status)}</Badge>
              </div>
              <p className="text-xs text-muted-foreground">
                {attempt.sent_at
                  ? `Sent ${formatDateTime(attempt.sent_at)}`
                  : `Scheduled ${formatDateTime(attempt.scheduled_at)}`}
                {attempt.pending_action_id ? (
                  <>
                    {" · "}
                    <Link className="underline" href="/pending-actions">
                      Approval
                    </Link>
                  </>
                ) : null}
              </p>
              {attempt.rendered_body ? (
                <p className="mt-1 whitespace-pre-wrap text-muted-foreground">
                  {attempt.rendered_body}
                </p>
              ) : null}
            </div>
          ))
        )}
      </div>

      <div className="space-y-1">
        <h3 className="font-medium">Timeline</h3>
        {prospect.events.length === 0 ? (
          <p className="text-sm text-muted-foreground">No events yet.</p>
        ) : (
          <ol className="space-y-1 border-l pl-3 text-sm">
            {prospect.events.map((event, index) => (
              <li key={`${event.event_type}-${event.occurred_at}-${index}`}>
                <span className="font-medium">{humanize(event.event_type)}</span>
                {event.step_index !== null ? ` (step ${event.step_index + 1})` : ""}
                <span className="text-muted-foreground">
                  {" "}
                  · {formatDateTime(event.occurred_at)}
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>
    </div>
  );
}

function ProspectSheet({
  workspaceId,
  prospectId,
  onClose,
}: {
  workspaceId: string;
  prospectId: string;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const detailKey = queryKeys.revenueEngine.prospect(workspaceId, prospectId);
  const detail = useQuery({
    queryKey: detailKey,
    queryFn: () => revenueEngineApi.getProspect(workspaceId, prospectId),
  });

  const invalidate = () =>
    void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.all(workspaceId) });

  const research = useMutation({
    mutationFn: () => revenueEngineApi.researchProspect(workspaceId, prospectId),
    onSuccess: (data) => {
      queryClient.setQueryData(detailKey, data);
      toast.success("Research refreshed");
      invalidate();
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Research failed")),
  });
  const enroll = useMutation({
    mutationFn: () => revenueEngineApi.enrollProspect(workspaceId, prospectId),
    onSuccess: (data) => {
      toast.success(`Enrolled (${humanize(data.status)})`);
      invalidate();
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Enroll failed")),
  });
  const suppress = useMutation({
    mutationFn: () => revenueEngineApi.suppressProspect(workspaceId, prospectId, "manual"),
    onSuccess: () => {
      toast.success("Prospect suppressed");
      invalidate();
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Suppress failed")),
  });
  const busy = research.isPending || enroll.isPending || suppress.isPending;

  return (
    <Sheet open onOpenChange={(open) => (open ? undefined : onClose())}>
      <SheetContent className="w-full overflow-y-auto sm:max-w-xl">
        <SheetHeader>
          <SheetTitle>{detail.data?.full_name ?? "Prospect"}</SheetTitle>
          <SheetDescription>
            {[detail.data?.title, detail.data?.company_name].filter(Boolean).join(" · ") || " "}
          </SheetDescription>
          <div className="flex flex-wrap gap-2 pt-2">
            <Button size="sm" variant="outline" disabled={busy} onClick={() => research.mutate()}>
              Re-run research
            </Button>
            <Button size="sm" disabled={busy} onClick={() => enroll.mutate()}>
              Enroll
            </Button>
            <Button
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => suppress.mutate()}
            >
              Suppress
            </Button>
          </div>
        </SheetHeader>
        <QueryState
          isPending={detail.isPending}
          error={detail.error}
          onRetry={() => void detail.refetch()}
          label="prospect"
        >
          {() => (detail.data ? <ProspectDetailView prospect={detail.data} /> : null)}
        </QueryState>
      </SheetContent>
    </Sheet>
  );
}

export function ProspectsTab({ workspaceId }: { workspaceId: string }) {
  const [status, setStatus] = useState(ALL);
  const [icpId, setIcpId] = useState(ALL);
  const [minFit, setMinFit] = useState("");
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<string | null>(null);

  const icps = useQuery({
    queryKey: queryKeys.revenueEngine.icps(workspaceId),
    queryFn: () => revenueEngineApi.listIcps(workspaceId),
  });

  const params = {
    status: status === ALL ? undefined : status,
    icp_id: icpId === ALL ? undefined : icpId,
    min_fit: minFit ? Number(minFit) : undefined,
    q: search.trim() || undefined,
    page,
    page_size: PAGE_SIZE,
  };
  const prospects = useQuery({
    queryKey: queryKeys.revenueEngine.prospects(workspaceId, params),
    queryFn: () => revenueEngineApi.listProspects(workspaceId, params),
  });
  const totalPages = prospects.data
    ? Math.max(1, Math.ceil(prospects.data.total / (prospects.data.page_size || PAGE_SIZE)))
    : 1;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-2">
        <Input
          className="w-56"
          placeholder="Search name, company, email"
          value={search}
          onChange={(event) => {
            setSearch(event.target.value);
            setPage(1);
          }}
        />
        <Select
          value={status}
          onValueChange={(value) => {
            setStatus(value);
            setPage(1);
          }}
        >
          <SelectTrigger className="w-40" aria-label="Status filter">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All statuses</SelectItem>
            {STATUSES.map((value) => (
              <SelectItem key={value} value={value}>
                {humanize(value)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select
          value={icpId}
          onValueChange={(value) => {
            setIcpId(value);
            setPage(1);
          }}
        >
          <SelectTrigger className="w-48" aria-label="ICP filter">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>All ICPs</SelectItem>
            {(icps.data ?? []).map((icp) => (
              <SelectItem key={icp.id} value={icp.id}>
                {icp.name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Input
          className="w-28"
          type="number"
          min={0}
          max={100}
          placeholder="Min fit"
          value={minFit}
          onChange={(event) => {
            setMinFit(event.target.value);
            setPage(1);
          }}
        />
      </div>
      <QueryState
        isPending={prospects.isPending}
        error={prospects.error}
        onRetry={() => void prospects.refetch()}
        label="prospects"
      >
        {() =>
          !prospects.data || prospects.data.items.length === 0 ? (
            <PageEmptyState
              title="No prospects"
              description="Prospects sourced from Apollo by your ICPs appear here."
            />
          ) : (
            <>
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Name</TableHead>
                    <TableHead>Company</TableHead>
                    <TableHead>Fit</TableHead>
                    <TableHead>Status</TableHead>
                    <TableHead>Research</TableHead>
                    <TableHead>Last contacted</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {prospects.data.items.map((row) => (
                    <TableRow
                      key={row.id}
                      className="cursor-pointer"
                      onClick={() => setSelected(row.id)}
                    >
                      <TableCell>
                        <div className="font-medium">{row.full_name ?? "—"}</div>
                        <div className="text-xs text-muted-foreground">{row.title}</div>
                      </TableCell>
                      <TableCell>{row.company_name ?? "—"}</TableCell>
                      <TableCell>
                        <FitBadge score={row.fit_score} />
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline">{humanize(row.status)}</Badge>
                      </TableCell>
                      <TableCell className="max-w-xs truncate text-sm text-muted-foreground">
                        {row.research_summary ?? "—"}
                      </TableCell>
                      <TableCell className="text-sm">
                        {formatDateTime(row.last_contacted_at)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              <div className="flex items-center justify-end gap-2 text-sm">
                <span className="text-muted-foreground">
                  Page {page} of {totalPages} · {prospects.data.total} total
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={page <= 1}
                  onClick={() => setPage(page - 1)}
                >
                  Previous
                </Button>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={page >= totalPages}
                  onClick={() => setPage(page + 1)}
                >
                  Next
                </Button>
              </div>
            </>
          )
        }
      </QueryState>
      {selected ? (
        <ProspectSheet
          key={selected}
          workspaceId={workspaceId}
          prospectId={selected}
          onClose={() => setSelected(null)}
        />
      ) : null}
    </div>
  );
}

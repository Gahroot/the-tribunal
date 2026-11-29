"use client";

import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Building2 } from "lucide-react";
import { useState, type ChangeEvent } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import {
  ACCOUNT_SEGMENTS,
  ACCOUNT_STATUSES,
  enterpriseApi,
  parseImportPayload,
  type EnterpriseAccountListParams,
  type EnterpriseAccountSort,
} from "@/lib/api/revenue-engine-enterprise";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { EnterpriseAccountSheet } from "./enterprise-account-sheet";
import { EnterpriseSettingsPanel } from "./enterprise-settings";
import { AccountStatusBadge, DecisionBadge } from "./enterprise-shared";
import { QueryState, TagInput, formatCents, humanize } from "./shared";

const ALL = "all";
const PAGE_SIZE = 25;

/** The list summary carries no commission rows; derive the demo stage from account status. */
const DEMO_STAGE: Record<string, string> = {
  commissioned: "Building",
  demo_ready: "Demo ready",
  in_outreach: "Demo sent",
  engaged: "Demo sent",
};

function ImportDialog({
  workspaceId,
  open,
  onOpenChange,
}: {
  workspaceId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [text, setText] = useState("");
  const [parseError, setParseError] = useState<string | null>(null);
  const mutation = useMutation({
    mutationFn: (raw: string) => enterpriseApi.importAccounts(workspaceId, parseImportPayload(raw)),
    onSuccess: (result) => {
      toast.success(
        `Imported ${result.total}: ${result.created} new, ${result.matched} matched, ${result.excluded} excluded`,
      );
      void queryClient.invalidateQueries({
        queryKey: queryKeys.revenueEngine.enterprise.all(workspaceId),
      });
      setText("");
      onOpenChange(false);
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Import failed.")),
  });

  const submit = () => {
    try {
      parseImportPayload(text);
      setParseError(null);
      mutation.mutate(text);
    } catch (error) {
      setParseError(error instanceof Error ? error.message : "Invalid JSON.");
    }
  };

  const onFile = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (file) setText(await file.text());
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Import pilot accounts</DialogTitle>
          <DialogDescription>
            Paste or upload <code>pilot_accounts.json</code> — an array of accounts, or{" "}
            <code>{"{ accounts: [...] }"}</code>. Accounts are deduped by domain, CIK and CRD.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1">
            <Label htmlFor="ea-import-file">JSON file</Label>
            <Input
              id="ea-import-file"
              type="file"
              accept="application/json,.json"
              onChange={onFile}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="ea-import-json">Or paste JSON</Label>
            <Textarea
              id="ea-import-json"
              className="min-h-40 font-mono text-xs"
              value={text}
              onChange={(event) => setText(event.target.value)}
              aria-invalid={Boolean(parseError)}
              aria-describedby={parseError ? "ea-import-error" : undefined}
            />
            {parseError ? (
              <p id="ea-import-error" role="alert" className="text-xs text-destructive">
                {parseError}
              </p>
            ) : null}
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button disabled={!text.trim() || mutation.isPending} onClick={submit}>
            {mutation.isPending ? "Importing…" : "Import"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function DiscoveryDialog({
  workspaceId,
  open,
  onOpenChange,
}: {
  workspaceId: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const queryClient = useQueryClient();
  const [queries, setQueries] = useState<string[]>(["private credit"]);
  const [limit, setLimit] = useState(25);
  const [fetchFormD, setFetchFormD] = useState(true);
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const mutation = useMutation({
    mutationFn: () =>
      enterpriseApi.runDiscovery(workspaceId, {
        queries,
        limit,
        fetch_form_d: fetchFormD,
        start_date: startDate || null,
        end_date: endDate || null,
      }),
    onSuccess: (result) => {
      toast.success(
        `SEC discovery found ${result.total}: ${result.created} new, ${result.matched} matched, ${result.excluded} excluded`,
      );
      void queryClient.invalidateQueries({
        queryKey: queryKeys.revenueEngine.enterprise.all(workspaceId),
      });
      onOpenChange(false);
    },
    onError: (error) => toast.error(getApiErrorMessage(error, "Discovery failed.")),
  });

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Run SEC discovery</DialogTitle>
          <DialogDescription>
            Searches SEC EDGAR Form D filings and upserts matching firms as accounts.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1">
            <Label htmlFor="ea-discovery-queries">Search phrases</Label>
            <TagInput id="ea-discovery-queries" value={queries} onChange={setQueries} />
          </div>
          <div className="grid gap-3 sm:grid-cols-3">
            <div className="space-y-1">
              <Label htmlFor="ea-discovery-limit">Limit</Label>
              <Input
                id="ea-discovery-limit"
                type="number"
                min={1}
                value={limit}
                onChange={(event) => setLimit(Number(event.target.value))}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="ea-discovery-start">From</Label>
              <Input
                id="ea-discovery-start"
                type="date"
                value={startDate}
                onChange={(event) => setStartDate(event.target.value)}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="ea-discovery-end">To</Label>
              <Input
                id="ea-discovery-end"
                type="date"
                value={endDate}
                onChange={(event) => setEndDate(event.target.value)}
              />
            </div>
          </div>
          <div className="flex items-center gap-2">
            <Switch id="ea-discovery-formd" checked={fetchFormD} onCheckedChange={setFetchFormD} />
            <Label htmlFor="ea-discovery-formd">Fetch Form D details</Label>
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button
            disabled={queries.length === 0 || limit < 1 || mutation.isPending}
            onClick={() => mutation.mutate()}
          >
            {mutation.isPending ? "Searching…" : "Run discovery"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function EnterpriseAccounts({ workspaceId }: { workspaceId: string }) {
  const [q, setQ] = useState("");
  const [segment, setSegment] = useState(ALL);
  const [status, setStatus] = useState(ALL);
  const [excluded, setExcluded] = useState(ALL);
  const [sort, setSort] = useState<EnterpriseAccountSort>("expected_contribution");
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<string | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [discoveryOpen, setDiscoveryOpen] = useState(false);

  const params: EnterpriseAccountListParams = {
    q: q.trim() || null,
    segment: segment === ALL ? null : segment,
    status: status === ALL ? null : status,
    excluded: excluded === ALL ? null : excluded === "excluded",
    sort,
    page,
    page_size: PAGE_SIZE,
  };
  const query = useQuery({
    queryKey: queryKeys.revenueEngine.enterprise.accounts(workspaceId, params),
    queryFn: () => enterpriseApi.listAccounts(workspaceId, params),
    placeholderData: keepPreviousData,
  });

  const filtered = Boolean(params.q || params.segment || params.status || params.excluded !== null);
  const resetPage =
    <T,>(setter: (value: T) => void) =>
    (value: T) => {
      setter(value);
      setPage(1);
    };
  const clearFilters = () => {
    setQ("");
    setSegment(ALL);
    setStatus(ALL);
    setExcluded(ALL);
    setPage(1);
  };

  const sourceActions = (
    <div className="flex flex-wrap justify-center gap-2">
      <Button onClick={() => setImportOpen(true)}>Import pilot accounts</Button>
      <Button variant="outline" onClick={() => setDiscoveryOpen(true)}>
        Run SEC discovery
      </Button>
    </div>
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-col gap-2 lg:flex-row lg:items-center">
        <Input
          aria-label="Search accounts"
          placeholder="Search name or domain…"
          value={q}
          onChange={(event) => resetPage(setQ)(event.target.value)}
          className="lg:max-w-xs"
        />
        <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap">
          <Select value={segment} onValueChange={resetPage(setSegment)}>
            <SelectTrigger className="sm:w-40" aria-label="Filter by segment">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All segments</SelectItem>
              {ACCOUNT_SEGMENTS.map((value) => (
                <SelectItem key={value} value={value}>
                  {humanize(value)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={status} onValueChange={resetPage(setStatus)}>
            <SelectTrigger className="sm:w-40" aria-label="Filter by status">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>All statuses</SelectItem>
              {ACCOUNT_STATUSES.map((value) => (
                <SelectItem key={value} value={value}>
                  {humanize(value)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Select value={excluded} onValueChange={resetPage(setExcluded)}>
            <SelectTrigger className="sm:w-36" aria-label="Filter by exclusion">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>Any exclusion</SelectItem>
              <SelectItem value="included">Included</SelectItem>
              <SelectItem value="excluded">Excluded</SelectItem>
            </SelectContent>
          </Select>
          <Select
            value={sort}
            onValueChange={(v) => resetPage(setSort)(v as EnterpriseAccountSort)}
          >
            <SelectTrigger className="sm:w-48" aria-label="Sort accounts">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="expected_contribution">Expected contribution</SelectItem>
              <SelectItem value="composite_score">Composite score</SelectItem>
              <SelectItem value="name">Name</SelectItem>
              <SelectItem value="created_at">Newest</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="flex gap-2 lg:ml-auto">
          <Button size="sm" variant="outline" onClick={() => setImportOpen(true)}>
            Import
          </Button>
          <Button size="sm" variant="outline" onClick={() => setDiscoveryOpen(true)}>
            SEC discovery
          </Button>
        </div>
      </div>

      <QueryState
        isPending={query.isPending}
        error={query.error}
        onRetry={() => void query.refetch()}
        label="enterprise accounts"
      >
        {() => {
          const data = query.data;
          if (!data || data.items.length === 0) {
            return filtered ? (
              <PageEmptyState
                title="No matching accounts"
                description="No accounts match these filters."
                action={
                  <Button variant="outline" onClick={clearFilters}>
                    Clear filters
                  </Button>
                }
              />
            ) : (
              <PageEmptyState
                icon={<Building2 className="size-8" />}
                title="No enterprise accounts yet"
                description="Import your pilot account list or run SEC discovery to find fund managers to research and qualify."
                action={sourceActions}
              />
            );
          }
          const pages = Math.max(1, Math.ceil(data.total / data.page_size));
          return (
            <div className="space-y-3">
              <div className="overflow-x-auto rounded-md border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>Account</TableHead>
                      <TableHead className="hidden md:table-cell">Segment</TableHead>
                      <TableHead>Status</TableHead>
                      <TableHead className="hidden sm:table-cell">Decision</TableHead>
                      <TableHead className="text-right">Expected contribution</TableHead>
                      <TableHead className="hidden lg:table-cell">Demo</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {data.items.map((account) => (
                      <TableRow
                        key={account.id}
                        className="cursor-pointer"
                        onClick={() => setSelected(account.id)}
                      >
                        <TableCell>
                          <button
                            type="button"
                            className="text-left font-medium hover:underline"
                            onClick={(event) => {
                              event.stopPropagation();
                              setSelected(account.id);
                            }}
                          >
                            {account.name}
                          </button>
                          <div className="text-xs text-muted-foreground">
                            {account.domain ?? "—"}
                            {account.paused ? " · paused" : ""}
                            {account.kill_switch ? " · kill switch" : ""}
                            {account.excluded ? " · excluded" : ""}
                          </div>
                        </TableCell>
                        <TableCell className="hidden md:table-cell">
                          {humanize(account.segment)}
                        </TableCell>
                        <TableCell>
                          <AccountStatusBadge status={account.status} />
                        </TableCell>
                        <TableCell className="hidden sm:table-cell">
                          <DecisionBadge decision={account.decision} />
                        </TableCell>
                        <TableCell className="text-right tabular-nums">
                          {formatCents(account.expected_contribution_cents)}
                        </TableCell>
                        <TableCell className="hidden lg:table-cell">
                          {DEMO_STAGE[account.status] ?? "—"}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
              <nav
                className="flex items-center justify-between text-sm"
                aria-label="Accounts pagination"
              >
                <span className="text-muted-foreground">
                  {data.total} accounts · page {data.page} of {pages}
                </span>
                <div className="flex gap-2">
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={page <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                  >
                    Previous
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={page >= pages}
                    onClick={() => setPage((p) => p + 1)}
                  >
                    Next
                  </Button>
                </div>
              </nav>
            </div>
          );
        }}
      </QueryState>

      <ImportDialog workspaceId={workspaceId} open={importOpen} onOpenChange={setImportOpen} />
      <DiscoveryDialog
        workspaceId={workspaceId}
        open={discoveryOpen}
        onOpenChange={setDiscoveryOpen}
      />
      <EnterpriseAccountSheet
        workspaceId={workspaceId}
        accountId={selected}
        onOpenChange={(open) => (!open ? setSelected(null) : undefined)}
      />
    </div>
  );
}

function EnterpriseFunnelPanel({ workspaceId }: { workspaceId: string }) {
  const query = useQuery({
    queryKey: queryKeys.revenueEngine.enterprise.funnel(workspaceId),
    queryFn: () => enterpriseApi.getFunnel(workspaceId),
  });
  const report = query.data;
  const economics = report?.demo_economics;
  return (
    <QueryState
      label="enterprise funnel"
      isPending={query.isPending}
      error={query.error}
      onRetry={() => void query.refetch()}
    >
      {() =>
        report &&
        economics && (
          <div className="space-y-4 text-sm">
            <p>
              Meetings: {String(report.meetings.booked ?? 0)} booked ·{" "}
              {String(report.meetings.held ?? 0)} held
            </p>
            <p>
              Signed {formatCents(Math.round((report.value.signed ?? 0) * 100))} · Collected{" "}
              {formatCents(Math.round((report.value.collected ?? 0) * 100))}
            </p>
            <p>
              {economics.demos_built} built · {economics.commissions} commissioned
            </p>
            <p>
              Build cost per demo: {formatCents(economics.cost_per_demo_cents)} · Kit reuse:{" "}
              {economics.kit_reuse_rate == null
                ? "—"
                : `${Math.round(economics.kit_reuse_rate * 100)}%`}
            </p>
            <p className="text-muted-foreground">
              Recorded build costs may be estimates. Kit reuse is the share of commissions using a
              kit.
            </p>
            {economics.trend.length > 0 && (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Commission month</TableHead>
                    <TableHead>Built</TableHead>
                    <TableHead>Build cost per demo</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {economics.trend.map((month) => (
                    <TableRow key={month.month}>
                      <TableCell>{month.month}</TableCell>
                      <TableCell>{month.demos_built}</TableCell>
                      <TableCell>{formatCents(month.cost_per_demo_cents)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>
        )
      }
    </QueryState>
  );
}

export function EnterpriseTab({ workspaceId }: { workspaceId: string }) {
  return (
    <Tabs defaultValue="accounts">
      <TabsList>
        <TabsTrigger value="accounts">Accounts</TabsTrigger>
        <TabsTrigger value="funnel">Funnel</TabsTrigger>
        <TabsTrigger value="settings">Settings</TabsTrigger>
      </TabsList>
      <TabsContent value="accounts" className="pt-4">
        <EnterpriseAccounts workspaceId={workspaceId} />
      </TabsContent>
      <TabsContent value="funnel" className="pt-4">
        <EnterpriseFunnelPanel workspaceId={workspaceId} />
      </TabsContent>
      <TabsContent value="settings" className="pt-4">
        <EnterpriseSettingsPanel workspaceId={workspaceId} />
      </TabsContent>
    </Tabs>
  );
}

"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { PageEmptyState } from "@/components/ui/page-state";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { revenueEngineApi } from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { cn } from "@/lib/utils";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { QueryState, formatMoney, humanize } from "./shared";

export function DealsTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const [stalledOnly, setStalledOnly] = useState(false);
  const deals = useQuery({
    queryKey: queryKeys.revenueEngine.deals(workspaceId, { stalled_only: stalledOnly }),
    queryFn: () => revenueEngineApi.listDeals(workspaceId, stalledOnly),
  });
  const invalidate = () =>
    void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.all(workspaceId) });

  const proposal = useMutation({
    mutationFn: (opportunityId: string) =>
      revenueEngineApi.draftProposal(workspaceId, opportunityId),
    onSuccess: (result) => {
      toast.success(`Proposal "${result.proposal.title}" drafted and sent for approval`);
      invalidate();
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Couldn't draft proposal")),
  });
  const nextAction = useMutation({
    mutationFn: (opportunityId: string) =>
      revenueEngineApi.recomputeNextAction(workspaceId, opportunityId),
    onSuccess: () => {
      toast.success("Next action updated");
      invalidate();
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Couldn't recompute next action")),
  });

  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <Switch id="stalled-only" checked={stalledOnly} onCheckedChange={setStalledOnly} />
        <Label htmlFor="stalled-only">Stalled only</Label>
      </div>
      <QueryState
        isPending={deals.isPending}
        error={deals.error}
        onRetry={() => void deals.refetch()}
        label="deals"
      >
        {() =>
          !deals.data || deals.data.length === 0 ? (
            <PageEmptyState
              title="No engine deals"
              description="Opportunities created from engine replies show up here with coaching."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Deal</TableHead>
                  <TableHead>Stage</TableHead>
                  <TableHead className="text-right">Amount</TableHead>
                  <TableHead>Health</TableHead>
                  <TableHead>Next action</TableHead>
                  <TableHead>Proposal</TableHead>
                  <TableHead />
                </TableRow>
              </TableHeader>
              <TableBody>
                {deals.data.map((deal) => {
                  const atRisk = deal.health === "at_risk";
                  const busy =
                    (proposal.isPending && proposal.variables === deal.opportunity_id) ||
                    (nextAction.isPending && nextAction.variables === deal.opportunity_id);
                  return (
                    <TableRow
                      key={deal.opportunity_id}
                      className={cn(
                        deal.stalled && "bg-rose-50 dark:bg-rose-950/30",
                        !deal.stalled && atRisk && "bg-amber-50 dark:bg-amber-950/30",
                      )}
                    >
                      <TableCell>
                        <Link href="/opportunities" className="font-medium hover:underline">
                          {deal.name}
                        </Link>
                        <div className="text-xs text-muted-foreground">
                          {[deal.contact_name, deal.company_name].filter(Boolean).join(" · ")}
                        </div>
                      </TableCell>
                      <TableCell>
                        {deal.stage_name ?? "—"}
                        <div className="text-xs text-muted-foreground">{humanize(deal.status)}</div>
                      </TableCell>
                      <TableCell className="text-right">
                        {formatMoney(deal.amount, deal.currency ?? "USD")}
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={deal.stalled ? "destructive" : atRisk ? "secondary" : "outline"}
                        >
                          {deal.stalled ? "Stalled" : humanize(deal.health)}
                        </Badge>
                        {deal.days_since_activity !== null ? (
                          <div className="text-xs text-muted-foreground">
                            {deal.days_since_activity}d since activity
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell className="max-w-xs text-sm">
                        {deal.next_action ?? "—"}
                        {deal.next_action_pending_action_id ? (
                          <Link className="ml-1 text-xs underline" href="/pending-actions">
                            Approval
                          </Link>
                        ) : null}
                      </TableCell>
                      <TableCell>
                        <Badge variant="outline">{humanize(deal.proposal_status)}</Badge>
                      </TableCell>
                      <TableCell className="space-x-2 whitespace-nowrap">
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={busy}
                          onClick={() => proposal.mutate(deal.opportunity_id)}
                        >
                          Draft proposal
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={busy}
                          onClick={() => nextAction.mutate(deal.opportunity_id)}
                        >
                          Recompute next action
                        </Button>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )
        }
      </QueryState>
    </div>
  );
}

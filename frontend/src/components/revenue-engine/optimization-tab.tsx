"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { PageEmptyState } from "@/components/ui/page-state";
import { revenueEngineApi } from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { QueryState, formatDateTime, humanize } from "./shared";

export function OptimizationTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const optimizations = useQuery({
    queryKey: queryKeys.revenueEngine.optimizations(workspaceId),
    queryFn: () => revenueEngineApi.listOptimizations(workspaceId),
  });
  const run = useMutation({
    mutationFn: () => revenueEngineApi.runOptimizer(workspaceId),
    onSuccess: (items) => {
      queryClient.setQueryData(queryKeys.revenueEngine.optimizations(workspaceId), items);
      toast.success("Optimizer finished");
      void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.icps(workspaceId) });
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Optimizer failed")),
  });

  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <Button onClick={() => run.mutate()} disabled={run.isPending}>
          Run optimizer
        </Button>
      </div>
      <QueryState
        isPending={optimizations.isPending}
        error={optimizations.error}
        onRetry={() => void optimizations.refetch()}
        label="optimizations"
      >
        {() =>
          !optimizations.data || optimizations.data.length === 0 ? (
            <PageEmptyState
              title="No optimizations yet"
              description="The optimizer proposes ICP, targeting and sequence changes from funnel results."
            />
          ) : (
            <div className="space-y-3">
              {optimizations.data.map((item) => (
                <Card key={item.id}>
                  <CardHeader>
                    <CardTitle className="flex flex-wrap items-center gap-2 text-base">
                      {item.title}
                      <Badge variant="outline">{humanize(item.kind)}</Badge>
                      <Badge variant={item.status === "applied" ? "default" : "secondary"}>
                        {humanize(item.status)}
                      </Badge>
                    </CardTitle>
                    <CardDescription>{formatDateTime(item.created_at)}</CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-2 text-sm">
                    {item.rationale ? <p>{item.rationale}</p> : null}
                    <pre className="overflow-x-auto rounded bg-muted p-2 text-xs">
                      {JSON.stringify(item.change, null, 2)}
                    </pre>
                    {item.pending_action_id ? (
                      <Link className="underline" href="/pending-actions">
                        Review in approvals
                      </Link>
                    ) : null}
                  </CardContent>
                </Card>
              ))}
            </div>
          )
        }
      </QueryState>
    </div>
  );
}

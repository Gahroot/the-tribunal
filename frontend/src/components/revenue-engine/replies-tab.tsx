"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { PageEmptyState } from "@/components/ui/page-state";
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
import { revenueEngineApi } from "@/lib/api/revenue-engine";
import { queryKeys } from "@/lib/query-keys";
import { cn } from "@/lib/utils";
import { getApiErrorMessage } from "@/lib/utils/errors";

import { QueryState, formatDateTime, formatRate, humanize } from "./shared";

const ALL = "all";
const CLASSIFICATIONS = [
  "interested",
  "question",
  "not_now",
  "not_interested",
  "unsubscribe",
  "out_of_office",
  "referral",
  "bounce",
  "other",
];

const CHIP_TONE: Record<string, string> = {
  interested: "bg-emerald-100 text-emerald-800 dark:bg-emerald-900/40 dark:text-emerald-300",
  question: "bg-sky-100 text-sky-800 dark:bg-sky-900/40 dark:text-sky-300",
  referral: "bg-violet-100 text-violet-800 dark:bg-violet-900/40 dark:text-violet-300",
  not_now: "bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-300",
  not_interested: "bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-300",
  unsubscribe: "bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-300",
  bounce: "bg-rose-100 text-rose-800 dark:bg-rose-900/40 dark:text-rose-300",
};

export function ClassificationChip({ value }: { value: string | null }) {
  return (
    <Badge
      className={cn(
        "border-transparent",
        CHIP_TONE[value ?? ""] ?? "bg-muted text-muted-foreground",
      )}
    >
      {humanize(value ?? "unclassified")}
    </Badge>
  );
}

export function RepliesTab({ workspaceId }: { workspaceId: string }) {
  const queryClient = useQueryClient();
  const [classification, setClassification] = useState(ALL);
  const params = { classification: classification === ALL ? undefined : classification };
  const replies = useQuery({
    queryKey: queryKeys.revenueEngine.replies(workspaceId, params),
    queryFn: () => revenueEngineApi.listReplies(workspaceId, params),
  });
  const reprocess = useMutation({
    mutationFn: (eventId: string) => revenueEngineApi.reprocessReply(workspaceId, eventId),
    onSuccess: (item) => {
      toast.success(`Reclassified as ${humanize(item.classification)}`);
      void queryClient.invalidateQueries({ queryKey: queryKeys.revenueEngine.all(workspaceId) });
    },
    onError: (err) => toast.error(getApiErrorMessage(err, "Reprocess failed")),
  });

  return (
    <div className="space-y-4">
      <Select value={classification} onValueChange={setClassification}>
        <SelectTrigger className="w-48" aria-label="Classification filter">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={ALL}>All classifications</SelectItem>
          {CLASSIFICATIONS.map((value) => (
            <SelectItem key={value} value={value}>
              {humanize(value)}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <QueryState
        isPending={replies.isPending}
        error={replies.error}
        onRetry={() => void replies.refetch()}
        label="replies"
      >
        {() =>
          !replies.data || replies.data.items.length === 0 ? (
            <PageEmptyState
              title="No replies yet"
              description="Inbound replies to engine emails are classified and listed here."
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>From</TableHead>
                  <TableHead>Reply</TableHead>
                  <TableHead>Classification</TableHead>
                  <TableHead>Next step</TableHead>
                  <TableHead>Received</TableHead>
                  <TableHead />
                </TableRow>
              </TableHeader>
              <TableBody>
                {replies.data.items.map((reply) => (
                  <TableRow key={reply.id}>
                    <TableCell>
                      <div className="font-medium">
                        {reply.prospect_name ?? reply.from_email ?? "—"}
                      </div>
                      <div className="text-xs text-muted-foreground">{reply.company_name}</div>
                    </TableCell>
                    <TableCell className="max-w-sm">
                      <div className="truncate font-medium">{reply.subject ?? "(no subject)"}</div>
                      <div className="line-clamp-2 text-xs text-muted-foreground">
                        {reply.excerpt}
                      </div>
                    </TableCell>
                    <TableCell>
                      <ClassificationChip value={reply.classification} />
                      {reply.confidence !== null ? (
                        <div className="text-xs text-muted-foreground">
                          {formatRate(reply.confidence)}
                        </div>
                      ) : null}
                    </TableCell>
                    <TableCell className="space-y-1 text-sm">
                      <div>{reply.suggested_action ?? "—"}</div>
                      <div className="flex flex-wrap gap-2 text-xs">
                        {reply.pending_action_id ? (
                          <Link className="underline" href="/pending-actions">
                            Pending approval
                          </Link>
                        ) : null}
                        {reply.opportunity_id ? (
                          <Link className="underline" href="/opportunities">
                            Opportunity
                          </Link>
                        ) : null}
                        {reply.meeting_booked ? (
                          <Badge variant="secondary">Meeting booked</Badge>
                        ) : null}
                      </div>
                    </TableCell>
                    <TableCell className="text-sm">{formatDateTime(reply.received_at)}</TableCell>
                    <TableCell>
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={reprocess.isPending && reprocess.variables === reply.id}
                        onClick={() => reprocess.mutate(reply.id)}
                      >
                        Reprocess
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )
        }
      </QueryState>
    </div>
  );
}

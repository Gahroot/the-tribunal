"use client";

import { useState, type ReactNode } from "react";

import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { StatusBadge } from "@/components/ui/status-badge";
import { Textarea } from "@/components/ui/textarea";

import { humanize } from "./shared";

const ACCOUNT_STATUS_DOTS: Record<string, string> = {
  discovered: "bg-muted-foreground",
  researched: "bg-info",
  qualified: "bg-success",
  disqualified: "bg-destructive",
  excluded: "bg-destructive",
  commissioned: "bg-warning",
  demo_ready: "bg-primary",
  in_outreach: "bg-info",
  engaged: "bg-primary",
  won: "bg-success",
  lost: "bg-muted-foreground",
};

const COMMISSION_STATE_DOTS: Record<string, string> = {
  queued: "bg-muted-foreground",
  building: "bg-info",
  verifying: "bg-info",
  verified: "bg-success",
  remediation: "bg-warning",
  rejected: "bg-destructive",
  deployed: "bg-primary",
  expired: "bg-muted-foreground",
  revoked: "bg-destructive",
  cancelled: "bg-muted-foreground",
};

const DECISION_DOTS: Record<string, string> = {
  qualified: "bg-success",
  disqualified: "bg-destructive",
  needs_review: "bg-warning",
};

export function AccountStatusBadge({ status }: { status: string }) {
  return (
    <StatusBadge dotClass={ACCOUNT_STATUS_DOTS[status] ?? "bg-muted-foreground"}>
      {humanize(status)}
    </StatusBadge>
  );
}

export function CommissionStateBadge({ state }: { state: string | null | undefined }) {
  if (!state) return <span className="text-muted-foreground">—</span>;
  return (
    <StatusBadge dotClass={COMMISSION_STATE_DOTS[state] ?? "bg-muted-foreground"}>
      {humanize(state)}
    </StatusBadge>
  );
}

export function DecisionBadge({ decision }: { decision: string | null | undefined }) {
  if (!decision) return <span className="text-muted-foreground">Not qualified yet</span>;
  return (
    <StatusBadge dotClass={DECISION_DOTS[decision] ?? "bg-muted-foreground"}>
      {humanize(decision)}
    </StatusBadge>
  );
}

/** Confidence may arrive as 0–1 or 0–100. */
export function formatConfidence(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const pct = value <= 1 ? value * 100 : value;
  return `${Math.round(pct)}%`;
}

export function toText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value);
}

/**
 * Confirm dialog for consequential actions (deploy, revoke, cancel, going live).
 * When `reasonLabel` is set, the operator must enter a reason before confirming.
 */
export function ConfirmAction({
  trigger,
  title,
  description,
  confirmLabel,
  destructive = false,
  reasonLabel,
  pending = false,
  onConfirm,
}: {
  trigger: (open: () => void) => ReactNode;
  title: string;
  description: ReactNode;
  confirmLabel: string;
  destructive?: boolean;
  reasonLabel?: string;
  pending?: boolean;
  onConfirm: (reason: string) => void | Promise<unknown>;
}) {
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const needsReason = Boolean(reasonLabel);
  const reasonId = `confirm-reason-${title.replace(/\W+/g, "-").toLowerCase()}`;

  const confirm = async () => {
    try {
      await onConfirm(reason.trim());
      setOpen(false);
      setReason("");
    } catch {
      // The caller's mutation surfaces the error; keep the dialog open.
    }
  };

  return (
    <>
      {trigger(() => setOpen(true))}
      <AlertDialog open={open} onOpenChange={setOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{title}</AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="text-sm text-muted-foreground">{description}</div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          {needsReason ? (
            <div className="space-y-1">
              <Label htmlFor={reasonId}>{reasonLabel}</Label>
              <Textarea
                id={reasonId}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
            </div>
          ) : null}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={pending}>Cancel</AlertDialogCancel>
            <Button
              variant={destructive ? "destructive" : "default"}
              disabled={pending || (needsReason && !reason.trim())}
              onClick={() => void confirm()}
            >
              {pending ? "Working…" : confirmLabel}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}

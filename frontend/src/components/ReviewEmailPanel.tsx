import { useEffect } from "react";
import { X } from "lucide-react";

import { useEmail } from "../hooks/useEmails";
import { emailDisplayText } from "../lib/email-text";
import { formatDateTime } from "../lib/format";
import type { EmailRow } from "../types/api";
import { ErrorState } from "./ErrorState";
import { Button } from "./ui/Button";
import { Skeleton } from "./ui/Skeleton";

/** Stored subject, sender, date, and body for one review row. Stays on Review. */
export function ReviewEmailPanel({
  email,
  onClose,
}: {
  email: EmailRow;
  onClose: () => void;
}) {
  const query = useEmail(email.id);
  const detail = query.data;
  const subject = (detail?.subject ?? email.subject) || "(no subject)";
  const sender = detail?.sender ?? email.sender;
  const received = detail?.received_date ?? email.received_date;
  const body = detail ? emailDisplayText(detail.body) : "";

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      if (document.querySelector('[role="dialog"]')) return;
      onClose();
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div
      id={`review-email-${email.id}`}
      role="region"
      aria-label="Email message"
      className="rounded-md border border-line bg-sunken px-3 py-3"
    >
      <div className="flex items-start justify-between gap-3">
        <h3 className="min-w-0 text-[14px] font-semibold text-text">{subject}</h3>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          onClick={onClose}
          aria-label="Close email"
          className="shrink-0 px-1.5"
        >
          <X className="size-3.5" aria-hidden /> Close
        </Button>
      </div>
      <dl className="mt-2 space-y-1 text-[12px]">
        <div>
          <dt className="inline font-medium text-text-3">From </dt>
          <dd className="inline font-mono text-text">{sender}</dd>
        </div>
        <div>
          <dt className="inline font-medium text-text-3">Received </dt>
          <dd className="inline font-mono text-text">{formatDateTime(received)}</dd>
        </div>
      </dl>
      {query.isLoading ? (
        <Skeleton className="mt-3 h-16 w-full" />
      ) : query.isError ? (
        <div className="mt-3">
          <ErrorState error={query.error} onRetry={() => query.refetch()} />
        </div>
      ) : (
        <p className="mt-3 whitespace-pre-wrap text-[13px] leading-relaxed text-text">
          {body || "No message text is stored for this email."}
        </p>
      )}
    </div>
  );
}

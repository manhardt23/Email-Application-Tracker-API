import { Link2 } from "lucide-react";

import type { ReviewCandidate } from "../types/api";
import { Button } from "./ui/Button";

function formatApplied(value: string | null): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    month: "short",
    day: "numeric",
    year: "numeric",
  }).format(date);
}

/** Stored match choices under a Needs review row. One click links that choice. */
export function ReviewCandidates({
  candidates,
  demo,
  linkingKey,
  onLink,
}: {
  candidates: ReviewCandidate[];
  demo: boolean;
  linkingKey: string | null;
  onLink: (candidate: ReviewCandidate) => void;
}) {
  if (candidates.length === 0) return null;
  return (
    <div className="rounded-md border border-[#f3e6d0] bg-[#fff7ea] px-3 py-3">
      <div className="mb-2 text-[11px] font-semibold uppercase tracking-[0.08em] text-[#b45309]">
        Candidate applications
      </div>
      <div className="space-y-2">
        {candidates.map((candidate) => {
          const applied = formatApplied(candidate.applied_date);
          return (
            <div
              key={`${candidate.kind}-${candidate.id}`}
              className="flex items-center justify-between gap-3 rounded-md border border-line bg-surface px-3 py-2.5"
            >
              <div className="min-w-0">
                <div className="truncate text-[13px] font-semibold text-text">{candidate.company}</div>
                <div className="truncate text-[12px] text-text-2">{candidate.title}</div>
                {applied ? (
                  <div className="text-[12px] text-text-3">Applied {applied}</div>
                ) : candidate.kind === "suggestion" ? (
                  <div className="text-[12px] text-text-3">Suggested role</div>
                ) : null}
              </div>
              {demo ? null : (
                <Button
                  size="sm"
                  variant="primary"
                  loading={linkingKey === `${candidate.kind}-${candidate.id}`}
                  aria-label={`Link ${candidate.company} ${candidate.title}`}
                  onClick={() => onLink(candidate)}
                >
                  <Link2 className="size-3.5" /> Link
                </Button>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

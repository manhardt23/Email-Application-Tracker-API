import { Fragment, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowRight, Link2, Search, Unlink } from "lucide-react";

import { ErrorState } from "../components/ErrorState";
import { LinkDrawer } from "../components/LinkDrawer";
import { PageHeader } from "../components/PageHeader";
import { PromoteDrawer } from "../components/PromoteDrawer";
import { ReviewCandidates } from "../components/ReviewCandidates";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { ClassificationTag } from "../components/ui/ClassificationTag";
import { EmptyState } from "../components/ui/EmptyState";
import { FilterPill } from "../components/ui/FilterPill";
import { Input } from "../components/ui/Input";
import { Skeleton } from "../components/ui/Skeleton";
import { Table, Td, Th, Tr } from "../components/ui/Table";
import { useToast } from "../components/ui/Toast";
import { EMAILS_PAGE_SIZE, useEmails, useLinkEmail, useUnlinkEmail } from "../hooks/useEmails";
import { isDemoSession } from "../lib/auth";
import { errorMessage, formatDateTime } from "../lib/format";
import { classifyEmail } from "../lib/semantic";
import type { EmailRow, ReviewCandidate } from "../types/api";

const CLASS_FILTERS = [
  { value: "all", label: "All" },
  { value: "Interview invite", label: "Interview invite" },
  { value: "Acknowledgement", label: "Acknowledgement" },
  { value: "Offer", label: "Offer" },
  { value: "Rejection", label: "Rejection" },
  { value: "Needs review", label: "Needs review" },
  { value: "Not relevant", label: "Not relevant" },
];

export function Emails() {
  const demo = isDemoSession();
  const toast = useToast();
  const [offset, setOffset] = useState(0);
  const [search, setSearch] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [classFilter, setClassFilter] = useState("all");
  const [promoteEmail, setPromoteEmail] = useState<EmailRow | null>(null);
  const [linkEmail, setLinkEmail] = useState<EmailRow | null>(null);
  const [linkingKey, setLinkingKey] = useState<string | null>(null);
  const query = useEmails(offset, classFilter, debouncedSearch);
  const unlink = useUnlinkEmail();
  const link = useLinkEmail();

  useEffect(() => {
    const timer = setTimeout(() => setDebouncedSearch(search), 300);
    return () => clearTimeout(timer);
  }, [search]);

  useEffect(() => {
    setOffset(0);
  }, [classFilter, debouncedSearch]);

  function handleUnlink(email: EmailRow) {
    unlink.mutate(email.id, {
      onSuccess: () => toast({ tone: "success", message: "Email unlinked from application." }),
      onError: (e) => toast({ tone: "error", message: errorMessage(e, "Could not unlink email.") }),
    });
  }

  const pageItems = query.data?.items ?? [];
  const total = query.data?.total ?? 0;
  const hasNextPage = offset + pageItems.length < total;

  function linkCandidate(email: EmailRow, candidate: ReviewCandidate) {
    const key = `${email.id}-${candidate.kind}-${candidate.id}`;
    setLinkingKey(key);
    const body =
      candidate.kind === "suggestion"
        ? { suggestion_id: candidate.id }
        : { application_id: candidate.id };
    link.mutate(
      { emailId: email.id, body },
      {
        onSuccess: () => toast({ tone: "success", message: "Email linked to application." }),
        onError: (e) => toast({ tone: "error", message: errorMessage(e, "Could not link email.") }),
        onSettled: () => setLinkingKey(null),
      },
    );
  }

  return (
    <>
      <PageHeader title="Emails" subtitle="All ingested & classified messages" />

      <div className="mb-4 flex flex-wrap items-center gap-2.5">
        <div className="relative min-w-[220px] flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-text-3" aria-hidden />
          <Input
            className="pl-9"
            placeholder="Search sender or subject…"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            aria-label="Search emails"
          />
        </div>
        <div className="flex flex-wrap gap-1.5">
          {CLASS_FILTERS.map((f) => (
            <FilterPill
              key={f.value}
              active={classFilter === f.value}
              onClick={() => setClassFilter(f.value)}
            >
              {f.label}
            </FilterPill>
          ))}
        </div>
      </div>

      <Card className="p-0">
        {query.isLoading ? (
          <div className="space-y-2 p-4">
            {Array.from({ length: 6 }).map((_, i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        ) : query.isError ? (
          <div className="p-4">
            <ErrorState error={query.error} onRetry={() => query.refetch()} />
          </div>
        ) : pageItems.length === 0 ? (
          <div className="p-4">
            <EmptyState
              title={offset > 0 || classFilter !== "all" || debouncedSearch ? "No emails match these filters." : "No emails ingested yet."}
              description={
                offset > 0 || classFilter !== "all" || debouncedSearch
                  ? "Adjust search or classification filters."
                  : "Trigger an email check from Jobs & workers to ingest messages."
              }
            />
          </div>
        ) : (
          <>
            <div className="p-2">
              <Table className="table-fixed border-separate border-spacing-0">
                <colgroup>
                  <col />
                  <col />
                  <col />
                  <col />
                  <col className="w-60" />
                </colgroup>
                <thead>
                  <tr>
                    <Th className="pl-3">From</Th>
                    <Th>Subject</Th>
                    <Th>Classification</Th>
                    <Th>Received</Th>
                    <Th className="sticky right-0 z-20 bg-surface text-right">Action</Th>
                  </tr>
                </thead>
                <tbody>
                  {pageItems.map((e) => {
                    const candidates =
                      classifyEmail(e).label === "Needs review"
                        ? (e.review_candidates?.candidates ?? [])
                        : [];
                    return (
                    <Fragment key={e.id}>
                    <Tr className={candidates.length > 0 ? "[&>td]:border-b-0" : undefined}>
                      <Td className="truncate pl-3 font-mono text-[12px] text-text" title={e.sender}>
                        {e.sender}
                      </Td>
                      <Td className="truncate text-text" title={e.subject || "(no subject)"}>
                        {e.subject || "(no subject)"}
                      </Td>
                      <Td className="overflow-hidden">
                        <ClassificationTag email={e} />
                      </Td>
                      <Td className="truncate font-mono text-text-3">{formatDateTime(e.received_date)}</Td>
                      <Td className="sticky right-0 z-10 whitespace-nowrap bg-surface text-right">
                        {demo ? (
                          e.application_id ? (
                            <Link
                              to={`/applications/${e.application_id}`}
                              className="text-[12px] text-text-3 hover:text-accent hover:underline"
                              onClick={(ev) => ev.stopPropagation()}
                            >
                              Linked
                            </Link>
                          ) : null
                        ) : e.application_id ? (
                          <div className="flex items-center justify-end gap-2.5">
                            <Link
                              to={`/applications/${e.application_id}`}
                              className="text-[12px] text-text-3 hover:text-accent hover:underline"
                              onClick={(ev) => ev.stopPropagation()}
                            >
                              Linked
                            </Link>
                            <Button
                              size="sm"
                              variant="ghost"
                              title="Unlink from application"
                              aria-label="Unlink from application"
                              onClick={() => handleUnlink(e)}
                            >
                              <Unlink className="size-3.5" />
                            </Button>
                          </div>
                        ) : (
                          <div className="flex items-center justify-end gap-1.5">
                            <Button size="sm" variant="secondary" onClick={() => setLinkEmail(e)}>
                              <Link2 className="size-3.5" /> Link
                            </Button>
                            <Button size="sm" variant="secondary" onClick={() => setPromoteEmail(e)}>
                              Promote <ArrowRight className="size-3.5" />
                            </Button>
                          </div>
                        )}
                      </Td>
                    </Tr>
                    {candidates.length > 0 ? (
                      <tr>
                        <td colSpan={5} className="border-b border-line px-2 pb-3">
                          <ReviewCandidates
                            candidates={candidates}
                            demo={demo}
                            linkingKey={
                              linkingKey?.startsWith(`${e.id}-`) ? linkingKey.slice(`${e.id}-`.length) : null
                            }
                            onLink={(candidate) => linkCandidate(e, candidate)}
                          />
                        </td>
                      </tr>
                    ) : null}
                    </Fragment>
                    );
                  })}
                </tbody>
              </Table>
            </div>
            <div className="flex items-center justify-between border-t border-line px-4 py-3">
              <span className="text-[12px] text-text-3">
                {total} email{total === 1 ? "" : "s"} · showing {offset + 1}–{offset + pageItems.length}
              </span>
              <div className="flex gap-2">
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={offset === 0}
                  onClick={() => setOffset(Math.max(0, offset - EMAILS_PAGE_SIZE))}
                >
                  Prev
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={!hasNextPage}
                  onClick={() => setOffset(offset + EMAILS_PAGE_SIZE)}
                >
                  Next
                </Button>
              </div>
            </div>
          </>
        )}
      </Card>

      {demo ? null : (
        <>
          <PromoteDrawer email={promoteEmail} open={promoteEmail !== null} onClose={() => setPromoteEmail(null)} />
          <LinkDrawer email={linkEmail} open={linkEmail !== null} onClose={() => setLinkEmail(null)} />
        </>
      )}
    </>
  );
}

import { Fragment, useState } from "react";
import { ArrowRight, Link2 } from "lucide-react";

import { ErrorState } from "../components/ErrorState";
import { LinkDrawer } from "../components/LinkDrawer";
import { PageHeader } from "../components/PageHeader";
import { PromoteDrawer } from "../components/PromoteDrawer";
import { ReviewCandidates } from "../components/ReviewCandidates";
import { Button } from "../components/ui/Button";
import { Card } from "../components/ui/Card";
import { ClassificationTag } from "../components/ui/ClassificationTag";
import { EmptyState } from "../components/ui/EmptyState";
import { Skeleton } from "../components/ui/Skeleton";
import { Table, Td, Th, Tr } from "../components/ui/Table";
import { useToast } from "../components/ui/Toast";
import { EMAILS_PAGE_SIZE, useEmails, useLinkEmail } from "../hooks/useEmails";
import { isDemoSession } from "../lib/auth";
import { errorMessage, formatDateTime } from "../lib/format";
import type { EmailRow, ReviewCandidate } from "../types/api";

export function Review() {
  const demo = isDemoSession();
  const toast = useToast();
  const [offset, setOffset] = useState(0);
  const [promoteEmail, setPromoteEmail] = useState<EmailRow | null>(null);
  const [linkEmail, setLinkEmail] = useState<EmailRow | null>(null);
  const [linkingKey, setLinkingKey] = useState<string | null>(null);
  const query = useEmails(offset, "Needs review");
  const link = useLinkEmail();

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
      <PageHeader title="Review" subtitle="Unmatched job emails" />

      <Card className="p-0">
        {query.isLoading ? (
          <div className="space-y-2 p-4">
            {Array.from({ length: 4 }).map((_, i) => (
              <Skeleton key={i} className="h-9 w-full" />
            ))}
          </div>
        ) : query.isError ? (
          <div className="p-4">
            <ErrorState error={query.error} onRetry={() => query.refetch()} />
          </div>
        ) : total === 0 ? (
          <div className="p-4">
            <EmptyState
              title="Nothing waiting for review."
              description="Job emails that could not be matched to an application show up here."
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
                  {pageItems.map((email) => {
                    const candidates = email.review_candidates?.candidates ?? [];
                    return (
                      <Fragment key={email.id}>
                        <Tr className={candidates.length > 0 ? "[&>td]:border-b-0" : undefined}>
                          <Td className="truncate pl-3 font-mono text-[12px] text-text" title={email.sender}>
                            {email.sender}
                          </Td>
                          <Td className="truncate text-text" title={email.subject || "(no subject)"}>
                            {email.subject || "(no subject)"}
                          </Td>
                          <Td className="overflow-hidden">
                            <ClassificationTag email={email} />
                          </Td>
                          <Td className="truncate font-mono text-text-3">
                            {formatDateTime(email.received_date)}
                          </Td>
                          <Td className="sticky right-0 z-10 whitespace-nowrap bg-surface text-right">
                            {demo ? null : (
                              <div className="flex items-center justify-end gap-1.5">
                                <Button
                                  size="sm"
                                  variant="secondary"
                                  onClick={() => setLinkEmail(email)}
                                >
                                  <Link2 className="size-3.5" /> Link
                                </Button>
                                <Button
                                  size="sm"
                                  variant="secondary"
                                  onClick={() => setPromoteEmail(email)}
                                >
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
                                  linkingKey?.startsWith(`${email.id}-`)
                                    ? linkingKey.slice(`${email.id}-`.length)
                                    : null
                                }
                                onLink={(candidate) => linkCandidate(email, candidate)}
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
          <PromoteDrawer
            email={promoteEmail}
            open={promoteEmail !== null}
            onClose={() => setPromoteEmail(null)}
          />
          <LinkDrawer email={linkEmail} open={linkEmail !== null} onClose={() => setLinkEmail(null)} />
        </>
      )}
    </>
  );
}

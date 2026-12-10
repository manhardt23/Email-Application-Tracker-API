import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { queryKeys } from "../lib/query-keys";
import type {
  EmailRow,
  LinkEmailRequest,
  Paginated,
  PromoteRequest,
  PromoteResponse,
} from "../types/api";

const PAGE_SIZE = 50;

export function useEmails(offset: number, classification = "all", q = "") {
  return useQuery({
    queryKey: queryKeys.emails.list(offset, classification, q),
    queryFn: async () => {
      const params: Record<string, string | number> = { limit: PAGE_SIZE, offset };
      if (classification !== "all") params.classification = classification;
      const term = q.trim();
      if (term) params.q = term;
      return (await api.get<Paginated<EmailRow>>("/emails", { params })).data;
    },
    placeholderData: keepPreviousData,
  });
}

export function useReviewCount() {
  return useQuery({
    queryKey: queryKeys.emails.reviewCount,
    queryFn: async () => (await api.get<{ count: number }>("/emails/review-count")).data,
  });
}

/** Promote invalidates emails + review + applications + dashboard (design contract). */
export function usePromoteEmail() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ emailId, body }: { emailId: number; body: PromoteRequest }) =>
      (await api.post<PromoteResponse>(`/emails/${emailId}/promote`, body)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.emails.all });
      qc.invalidateQueries({ queryKey: queryKeys.emails.review });
      qc.invalidateQueries({ queryKey: queryKeys.applications.all });
      qc.invalidateQueries({ queryKey: queryKeys.dashboard.all });
    },
  });
}

/** Link an already-classified email to an existing application (no stage change). */
export function useLinkEmail() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ emailId, body }: { emailId: number; body: LinkEmailRequest }) =>
      (await api.post<EmailRow>(`/emails/${emailId}/link`, body)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.emails.all });
      qc.invalidateQueries({ queryKey: queryKeys.emails.review });
      qc.invalidateQueries({ queryKey: queryKeys.applications.all });
    },
  });
}

/** Unlink corrects a mistaken link/promote; preserves the email's classification. */
export function useUnlinkEmail() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (emailId: number) =>
      (await api.post<EmailRow>(`/emails/${emailId}/unlink`)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.emails.all });
      qc.invalidateQueries({ queryKey: queryKeys.applications.all });
    },
  });
}

export { PAGE_SIZE as EMAILS_PAGE_SIZE };

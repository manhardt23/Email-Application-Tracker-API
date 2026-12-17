import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";

import { api } from "../lib/api";
import { queryKeys } from "../lib/query-keys";
import type {
  EmailDetail,
  EmailRow,
  LinkEmailRequest,
  NotRelevantResponse,
  NotRelevantUndo,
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

/** One email, including the stored body, for the open review row. */
export function useEmail(id: number | null) {
  return useQuery({
    queryKey: queryKeys.emails.detail(id ?? 0),
    queryFn: async () => (await api.get<EmailDetail>(`/emails/${id}`)).data,
    enabled: id !== null,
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

function isNeedsReviewList(queryKey: QueryKey): boolean {
  const listAt = queryKey.indexOf("list");
  return listAt >= 0 && queryKey[listAt + 2] === "Needs review";
}

function isReviewCount(queryKey: QueryKey): boolean {
  return queryKey.includes("review-count");
}

/** Drop a review card, or put it back, before the list and badge refetch. */
export function applyReviewNotRelevant(
  qc: QueryClient,
  emailId: number,
  mode: "remove" | "restore",
  restored?: EmailRow,
) {
  for (const query of qc.getQueryCache().findAll({ queryKey: queryKeys.emails.all })) {
    const key = query.queryKey;
    if (isReviewCount(key)) {
      qc.setQueryData<{ count: number }>(key, (current) => {
        if (!current) return current;
        const count = mode === "remove" ? Math.max(0, current.count - 1) : current.count + 1;
        return { count };
      });
    }
    if (!isNeedsReviewList(key)) continue;
    qc.setQueryData<Paginated<EmailRow>>(key, (current) => {
      if (!current) return current;
      if (mode === "remove") {
        const items = current.items.filter((row) => row.id !== emailId);
        const removed = items.length !== current.items.length;
        return {
          ...current,
          items,
          total: removed ? Math.max(0, current.total - 1) : current.total,
        };
      }
      if (!restored || current.items.some((row) => row.id === restored.id)) return current;
      return { ...current, items: [restored, ...current.items], total: current.total + 1 };
    });
  }
}

/** Writers mark a review email Not relevant. The card and badge update immediately. */
export function useMarkEmailNotRelevant() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (emailId: number) =>
      (await api.post<NotRelevantResponse>(`/emails/${emailId}/not-relevant`)).data,
    onMutate: async (emailId) => {
      await qc.cancelQueries({ queryKey: queryKeys.emails.all });
      const snapshots = qc.getQueriesData({ queryKey: queryKeys.emails.all });
      applyReviewNotRelevant(qc, emailId, "remove");
      return { snapshots };
    },
    onError: (_error, _emailId, context) => {
      context?.snapshots.forEach(([key, data]) => {
        qc.setQueryData(key, data);
      });
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.emails.all });
    },
  });
}

/** Undo puts the email back in Needs review with its previous is_application value. */
export function useUndoEmailNotRelevant() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ emailId, is_application }: NotRelevantUndo) =>
      (
        await api.post<EmailRow>(`/emails/${emailId}/not-relevant/undo`, {
          is_application,
        })
      ).data,
    onMutate: async ({ emailId, is_application, email }) => {
      await qc.cancelQueries({ queryKey: queryKeys.emails.all });
      const snapshots = qc.getQueriesData({ queryKey: queryKeys.emails.all });
      applyReviewNotRelevant(qc, emailId, "restore", {
        ...email,
        needs_review: true,
        is_application,
      });
      return { snapshots };
    },
    onError: (_error, _vars, context) => {
      context?.snapshots.forEach(([key, data]) => {
        qc.setQueryData(key, data);
      });
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: queryKeys.emails.all });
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

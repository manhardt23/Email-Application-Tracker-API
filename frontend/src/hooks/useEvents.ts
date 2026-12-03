import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { queryKeys } from "../lib/query-keys";
import type { Application, JobEvent, JobEventWrite, Paginated } from "../types/api";

export function useJobEvents(upcoming: boolean, rangeStart = "", rangeEnd = "") {
  return useQuery({
    queryKey: queryKeys.events.list(upcoming, rangeStart, rangeEnd),
    queryFn: async () =>
      (
        await api.get<{ items: JobEvent[]; total: number }>("/events", {
          params: {
            ...(upcoming ? { upcoming: true } : {}),
            ...(rangeStart ? { range_start: rangeStart } : {}),
            ...(rangeEnd ? { range_end: rangeEnd } : {}),
          },
        })
      ).data,
  });
}

export function useEventApplications() {
  return useQuery({
    queryKey: [...queryKeys.applications.all, "event-options"] as const,
    queryFn: async () =>
      (
        await api.get<Paginated<Application>>("/applications", {
          params: { limit: 200, offset: 0 },
        })
      ).data,
  });
}

export function useCreateEvent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: JobEventWrite) => (await api.post<JobEvent>("/events", body)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.events.all });
    },
  });
}

export function useUpdateEvent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, body }: { id: number; body: Partial<JobEventWrite> }) =>
      (await api.put<JobEvent>(`/events/${id}`, body)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.events.all });
    },
  });
}

export function useDeleteEvent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      await api.delete(`/events/${id}`);
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.events.all });
    },
  });
}

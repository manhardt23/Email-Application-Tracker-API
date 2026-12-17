import { sessionCacheScope } from "./auth";

/** Centralized React Query keys so mutations can invalidate precisely.

Every key starts with the session scope. The demo seed restarts application
and event ids at 1, and this cache keeps entries for 30 seconds, so an
unscoped entry would let a demo row be saved or deleted as the real one.
*/
export function createQueryKeys(scope: string) {
  const key = <const T extends readonly unknown[]>(parts: T) => [scope, ...parts] as const;
  return {
    auth: {
      me: key(["auth", "me"]),
    },
    health: key(["health"]),
    dashboard: {
      all: key(["dashboard"]),
      metrics: key(["dashboard", "metrics"]),
      glance: key(["dashboard", "glance"]),
      overTime: (days: number, granularity: string) =>
        key(["dashboard", "applications-over-time", days, granularity]),
      statusBreakdown: key(["dashboard", "status-breakdown"]),
      roles: key(["dashboard", "role-breakdown"]),
      recent: key(["dashboard", "recent-applications"]),
    },
    applications: {
      all: key(["applications"]),
      list: (stage: string, q: string, offset: number) =>
        key(["applications", "list", stage, q, offset]),
      detail: (id: number) => key(["applications", "detail", id]),
      emails: (id: number) => key(["applications", "emails", id]),
    },
    emails: {
      all: key(["emails"]),
      list: (offset: number, classification = "all", q = "") =>
        key(["emails", "list", offset, classification, q]),
      review: key(["emails", "review"]),
      reviewCount: key(["emails", "review-count"]),
      detail: (id: number) => key(["emails", "detail", id]),
    },
    jobs: {
      all: key(["jobs"]),
      list: key(["jobs", "list"]),
      status: (id: string) => key(["jobs", "status", id]),
    },
    finder: {
      suggestions: key(["finder", "suggestions"]),
    },
    events: {
      all: key(["events"]),
      list: (upcoming: boolean, rangeStart: string, rangeEnd: string) =>
        key(["events", "list", upcoming, rangeStart, rangeEnd]),
    },
    stats: key(["stats"]),
  };
}

function liveKeys() {
  return createQueryKeys(sessionCacheScope());
}

export const queryKeys = {
  get auth() {
    return liveKeys().auth;
  },
  get health() {
    return liveKeys().health;
  },
  get dashboard() {
    return liveKeys().dashboard;
  },
  get applications() {
    return liveKeys().applications;
  },
  get emails() {
    return liveKeys().emails;
  },
  get jobs() {
    return liveKeys().jobs;
  },
  get finder() {
    return liveKeys().finder;
  },
  get events() {
    return liveKeys().events;
  },
  get stats() {
    return liveKeys().stats;
  },
};

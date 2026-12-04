import { useMemo, useState } from "react";
import { Link } from "react-router-dom";

import { ErrorState } from "../components/ErrorState";
import { PageHeader } from "../components/PageHeader";
import { Button } from "../components/ui/Button";
import { Card, CardHeader } from "../components/ui/Card";
import { Drawer } from "../components/ui/Drawer";
import { EmptyState } from "../components/ui/EmptyState";
import { Input, Textarea } from "../components/ui/Input";
import { Select } from "../components/ui/Select";
import { Skeleton } from "../components/ui/Skeleton";
import { Table, Td, Th, Tr } from "../components/ui/Table";
import { useToast } from "../components/ui/Toast";
import {
  useCreateEvent,
  useDeleteEvent,
  useEventApplications,
  useJobEvents,
  useUpdateEvent,
} from "../hooks/useEvents";
import { isDemoSession } from "../lib/auth";
import { errorMessage, formatInNewYork, nyDateKey, wallClockInNewYork } from "../lib/format";
import type { JobEvent, JobEventType, JobEventWrite } from "../types/api";

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"] as const;

const TYPE_LABEL: Record<JobEventType, string> = {
  interview: "Interview",
  assessment: "Assessment",
  application_due: "Application due",
  task_due: "Task due",
  other: "Other",
};

const TYPE_STYLE: Record<JobEventType, { fg: string; bg: string; border: string }> = {
  interview: { fg: "#4338ca", bg: "#eef2ff", border: "#c7d2fe" },
  assessment: { fg: "#b45309", bg: "#fff7ea", border: "#fde68a" },
  application_due: { fg: "#b91c1c", bg: "#fef2f2", border: "#fecaca" },
  task_due: { fg: "#0f766e", bg: "#f0fdfa", border: "#99f6e4" },
  other: { fg: "#6d28d9", bg: "#f5f3ff", border: "#ddd6fe" },
};

type Draft = {
  id: number | null;
  applicationId: string;
  eventType: JobEventType;
  date: string;
  time: string;
  endDate: string;
  endTime: string;
  duration: string;
  notes: string;
  link: string;
};

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

function nyToday(): { year: number; month: number; key: string } {
  const key = nyDateKey(new Date().toISOString());
  const [year, month] = key.split("-").map(Number);
  return { year, month, key };
}

function daysInMonth(year: number, month: number): number {
  return new Date(Date.UTC(year, month, 0)).getUTCDate();
}

function weekdayOf(year: number, month: number, day: number): number {
  // 16:00 UTC is still the same civil date in America/New_York.
  const instant = new Date(Date.UTC(year, month - 1, day, 16, 0, 0));
  const name = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    weekday: "short",
  }).format(instant);
  return WEEKDAYS.indexOf(name as (typeof WEEKDAYS)[number]);
}

function shiftMonth(year: number, month: number, delta: number): { year: number; month: number } {
  const index = year * 12 + (month - 1) + delta;
  return { year: Math.floor(index / 12), month: (index % 12) + 1 };
}

type Cell = { key: string; day: number; inMonth: boolean };

function monthCells(year: number, month: number): Cell[] {
  const first = weekdayOf(year, month, 1);
  const count = daysInMonth(year, month);
  const cells: Cell[] = [];
  const previous = shiftMonth(year, month, -1);
  const previousCount = daysInMonth(previous.year, previous.month);
  for (let index = 0; index < first; index += 1) {
    const day = previousCount - first + 1 + index;
    cells.push({
      key: `${previous.year}-${pad(previous.month)}-${pad(day)}`,
      day,
      inMonth: false,
    });
  }
  for (let day = 1; day <= count; day += 1) {
    cells.push({ key: `${year}-${pad(month)}-${pad(day)}`, day, inMonth: true });
  }
  const next = shiftMonth(year, month, 1);
  let day = 1;
  while (cells.length % 7 !== 0) {
    cells.push({
      key: `${next.year}-${pad(next.month)}-${pad(day)}`,
      day,
      inMonth: false,
    });
    day += 1;
  }
  return cells;
}

function emptyDraft(applicationId = ""): Draft {
  const today = nyToday();
  return {
    id: null,
    applicationId,
    eventType: "interview",
    date: today.key,
    time: "14:00",
    endDate: "",
    endTime: "",
    duration: "",
    notes: "",
    link: "",
  };
}

function draftFromEvent(event: JobEvent): Draft {
  const start = wallClockInNewYork(event.start_or_due);
  const end = event.end_at ? wallClockInNewYork(event.end_at) : { date: "", time: "" };
  return {
    id: event.id,
    applicationId: String(event.application_id),
    eventType: event.event_type,
    date: start.date,
    time: start.time,
    endDate: end.date,
    endTime: end.time,
    duration: event.duration_minutes ? String(event.duration_minutes) : "",
    notes: event.notes ?? "",
    link: event.link ?? "",
  };
}

function TypePill({ type }: { type: JobEventType }) {
  const tone = TYPE_STYLE[type];
  return (
    <span
      className="inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium"
      style={{ color: tone.fg, backgroundColor: tone.bg, borderColor: tone.border }}
    >
      {TYPE_LABEL[type]}
    </span>
  );
}

export function Schedule() {
  const demo = isDemoSession();
  const toast = useToast();
  const today = nyToday();
  const [cursor, setCursor] = useState({ year: today.year, month: today.month });
  const [draft, setDraft] = useState<Draft | null>(null);

  const rangeStart = `${cursor.year}-${pad(cursor.month)}-01T00:00:00`;
  const rangeEnd = `${cursor.year}-${pad(cursor.month)}-${pad(daysInMonth(cursor.year, cursor.month))}T23:59:59`;
  const month = useJobEvents(false, rangeStart, rangeEnd);
  const upcoming = useJobEvents(true);
  const applications = useEventApplications();
  const create = useCreateEvent();
  const update = useUpdateEvent();
  const remove = useDeleteEvent();

  const byDay = useMemo(() => {
    const grouped = new Map<string, JobEvent[]>();
    for (const event of month.data?.items ?? []) {
      const key = nyDateKey(event.start_or_due);
      const list = grouped.get(key) ?? [];
      list.push(event);
      grouped.set(key, list);
    }
    return grouped;
  }, [month.data]);

  const cells = monthCells(cursor.year, cursor.month);
  const monthLabel = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York",
    month: "long",
    year: "numeric",
  }).format(new Date(Date.UTC(cursor.year, cursor.month - 1, 1, 16, 0, 0)));

  function openCreate() {
    const first = applications.data?.items[0];
    setDraft(emptyDraft(first ? String(first.id) : ""));
  }

  async function saveDraft() {
    if (!draft) return;
    const applicationId = Number(draft.applicationId);
    if (!applicationId) {
      toast({ tone: "info", message: "Choose a job." });
      return;
    }
    if (!draft.date || !draft.time) {
      toast({ tone: "info", message: "Enter a start or due time." });
      return;
    }
    const body: JobEventWrite = {
      application_id: applicationId,
      event_type: draft.eventType,
      start_or_due: `${draft.date}T${draft.time}:00`,
      notes: draft.notes.trim() ? draft.notes.trim() : null,
      link: draft.link.trim() ? draft.link.trim() : null,
    };
    if (draft.endDate && draft.endTime) {
      body.end_at = `${draft.endDate}T${draft.endTime}:00`;
    } else if (draft.id) {
      body.end_at = null;
    }
    if (draft.duration.trim()) {
      const minutes = Number(draft.duration);
      if (!Number.isInteger(minutes) || minutes < 1) {
        toast({ tone: "info", message: "Duration must be a positive number of minutes." });
        return;
      }
      body.duration_minutes = minutes;
    } else if (draft.id) {
      body.duration_minutes = null;
    }
    try {
      if (draft.id) {
        await update.mutateAsync({
          id: draft.id,
          body: {
            event_type: body.event_type,
            start_or_due: body.start_or_due,
            end_at: body.end_at ?? null,
            duration_minutes: body.duration_minutes ?? null,
            notes: body.notes ?? null,
            link: body.link ?? null,
          },
        });
        toast({ tone: "success", message: "Event updated." });
      } else {
        await create.mutateAsync(body);
        toast({ tone: "success", message: "Event added." });
      }
      setDraft(null);
    } catch (error) {
      toast({ tone: "error", message: errorMessage(error, "Could not save the event.") });
    }
  }

  function handleDelete(event: JobEvent) {
    const confirmed = window.confirm(
      `Delete this ${TYPE_LABEL[event.event_type].toLowerCase()} for ${event.company}?`,
    );
    if (!confirmed) return;
    remove.mutate(event.id, {
      onSuccess: () => toast({ tone: "success", message: "Event deleted." }),
      onError: (error) =>
        toast({ tone: "error", message: errorMessage(error, "Could not delete the event.") }),
    });
  }

  const saving = create.isPending || update.isPending;

  return (
    <>
      <PageHeader
        title="Schedule"
        subtitle="Interviews, assessments, and due dates. Times are America/New_York."
        actions={
          demo ? null : (
            <Button variant="primary" onClick={openCreate}>
              Add event
            </Button>
          )
        }
      />

      <Card>
        <CardHeader
          title={monthLabel}
          action={
            <div className="flex items-center gap-1.5">
              <Button
                size="sm"
                onClick={() => setCursor(shiftMonth(cursor.year, cursor.month, -1))}
              >
                Previous
              </Button>
              <Button size="sm" onClick={() => setCursor({ year: today.year, month: today.month })}>
                This month
              </Button>
              <Button
                size="sm"
                onClick={() => setCursor(shiftMonth(cursor.year, cursor.month, 1))}
              >
                Next
              </Button>
            </div>
          }
        />
        <div className="mb-3 flex flex-wrap items-center gap-1.5" aria-label="Event types">
          <span className="text-[11px] font-semibold uppercase tracking-wide text-text-3">Types</span>
          {(Object.keys(TYPE_LABEL) as JobEventType[]).map((type) => (
            <TypePill key={type} type={type} />
          ))}
        </div>
        {month.isLoading ? (
          <Skeleton className="h-[280px] w-full" />
        ) : month.isError ? (
          <ErrorState error={month.error} onRetry={() => month.refetch()} />
        ) : (
          <>
            <div className="mb-2 grid grid-cols-7 gap-1">
              {WEEKDAYS.map((day) => (
                <div key={day} className="px-1 text-[11px] font-semibold uppercase text-text-3">
                  {day}
                </div>
              ))}
            </div>
            <div className="grid grid-cols-7 gap-1">
              {cells.map((cell) => {
                const events = byDay.get(cell.key) ?? [];
                const isToday = cell.key === today.key;
                return (
                  <div
                    key={cell.key}
                    className="min-h-[88px] rounded-md border border-line p-1.5"
                    style={{
                      background: cell.inMonth ? "var(--color-surface)" : "var(--color-sunken)",
                      outline: isToday ? "2px solid var(--color-accent)" : undefined,
                    }}
                  >
                    <div
                      className="font-mono text-[11px]"
                      style={{ color: cell.inMonth ? "var(--color-text-2)" : "var(--color-text-3)" }}
                    >
                      {cell.day}
                    </div>
                    <div className="mt-1 flex flex-col gap-1">
                      {events.slice(0, 2).map((event) => (
                        <Link
                          key={event.id}
                          to={`/applications/${event.application_id}`}
                          className="truncate rounded-sm border px-1 py-0.5 text-[10px] leading-tight"
                          style={{
                            color: TYPE_STYLE[event.event_type].fg,
                            background: TYPE_STYLE[event.event_type].bg,
                            borderColor: TYPE_STYLE[event.event_type].border,
                          }}
                          title={`${TYPE_LABEL[event.event_type]} · ${event.company}`}
                        >
                          {TYPE_LABEL[event.event_type]}
                        </Link>
                      ))}
                      {events.length > 2 ? (
                        <span className="text-[10px] text-text-3">+{events.length - 2}</span>
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </div>
          </>
        )}
      </Card>

      <Card className="mt-3.5">
        <CardHeader title="Upcoming" />
        {upcoming.isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : upcoming.isError ? (
          <ErrorState error={upcoming.error} onRetry={() => upcoming.refetch()} />
        ) : (upcoming.data?.items.length ?? 0) === 0 ? (
          <EmptyState
            title="No upcoming events."
            description="Interviews, assessments, and application or task due dates show up here."
          />
        ) : (
          <Table>
            <thead>
              <Tr>
                <Th>When</Th>
                <Th>Type</Th>
                <Th>Job</Th>
                <Th>Notes</Th>
                <Th>Link</Th>
                {demo ? null : <Th />}
              </Tr>
            </thead>
            <tbody>
              {upcoming.data?.items.map((event) => (
                <Tr key={event.id}>
                  <Td className="whitespace-nowrap font-mono text-[12px] text-text">
                    {formatInNewYork(event.start_or_due)}
                  </Td>
                  <Td>
                    <TypePill type={event.event_type} />
                  </Td>
                  <Td>
                    <Link
                      to={`/applications/${event.application_id}`}
                      className="font-medium text-text hover:underline"
                    >
                      {event.company}
                    </Link>
                    <div className="text-[12px] text-text-3">{event.title}</div>
                  </Td>
                  <Td className="max-w-[220px] truncate">{event.notes || "—"}</Td>
                  <Td>
                    {event.link ? (
                      <a href={event.link} className="text-accent hover:underline" target="_blank" rel="noreferrer">
                        Open
                      </a>
                    ) : (
                      "—"
                    )}
                  </Td>
                  {demo ? null : (
                    <Td className="whitespace-nowrap text-right">
                      <Button size="sm" variant="ghost" onClick={() => setDraft(draftFromEvent(event))}>
                        Edit
                      </Button>
                      <Button size="sm" variant="danger" onClick={() => handleDelete(event)}>
                        Delete
                      </Button>
                    </Td>
                  )}
                </Tr>
              ))}
            </tbody>
          </Table>
        )}
      </Card>

      <Drawer
        open={draft !== null && !demo}
        onClose={() => setDraft(null)}
        title={draft?.id ? "Edit event" : "Add event"}
        context="Times are America/New_York."
        footer={
          <>
            <Button onClick={() => setDraft(null)}>Cancel</Button>
            <Button variant="primary" loading={saving} onClick={saveDraft}>
              Save
            </Button>
          </>
        }
      >
        {draft ? (
          <div className="flex flex-col gap-3">
            <label className="flex flex-col gap-1 text-[12px] text-text-2">
              Job
              <Select
                value={draft.applicationId}
                onChange={(event) => setDraft({ ...draft, applicationId: event.target.value })}
                disabled={draft.id !== null}
              >
                <option value="">Choose a job</option>
                {(applications.data?.items ?? []).map((application) => (
                  <option key={application.id} value={application.id}>
                    {application.company?.name ?? "Unknown"} — {application.position}
                  </option>
                ))}
              </Select>
            </label>
            <label className="flex flex-col gap-1 text-[12px] text-text-2">
              Type
              <Select
                value={draft.eventType}
                onChange={(event) =>
                  setDraft({ ...draft, eventType: event.target.value as JobEventType })
                }
              >
                {(Object.keys(TYPE_LABEL) as JobEventType[]).map((type) => (
                  <option key={type} value={type}>
                    {TYPE_LABEL[type]}
                  </option>
                ))}
              </Select>
            </label>
            <div className="grid grid-cols-2 gap-2">
              <label className="flex flex-col gap-1 text-[12px] text-text-2">
                Date
                <Input
                  type="date"
                  value={draft.date}
                  onChange={(event) => setDraft({ ...draft, date: event.target.value })}
                />
              </label>
              <label className="flex flex-col gap-1 text-[12px] text-text-2">
                Start or due
                <Input
                  type="time"
                  value={draft.time}
                  onChange={(event) => setDraft({ ...draft, time: event.target.value })}
                />
              </label>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <label className="flex flex-col gap-1 text-[12px] text-text-2">
                End date
                <Input
                  type="date"
                  value={draft.endDate}
                  onChange={(event) => setDraft({ ...draft, endDate: event.target.value })}
                />
              </label>
              <label className="flex flex-col gap-1 text-[12px] text-text-2">
                End time
                <Input
                  type="time"
                  value={draft.endTime}
                  onChange={(event) => setDraft({ ...draft, endTime: event.target.value })}
                />
              </label>
            </div>
            <label className="flex flex-col gap-1 text-[12px] text-text-2">
              Duration in minutes
              <Input
                inputMode="numeric"
                value={draft.duration}
                placeholder="Optional"
                onChange={(event) => setDraft({ ...draft, duration: event.target.value })}
              />
            </label>
            <label className="flex flex-col gap-1 text-[12px] text-text-2">
              Notes
              <Textarea
                value={draft.notes}
                onChange={(event) => setDraft({ ...draft, notes: event.target.value })}
              />
            </label>
            <label className="flex flex-col gap-1 text-[12px] text-text-2">
              Link
              <Input
                value={draft.link}
                placeholder="https://"
                onChange={(event) => setDraft({ ...draft, link: event.target.value })}
              />
            </label>
          </div>
        ) : null}
      </Drawer>
    </>
  );
}

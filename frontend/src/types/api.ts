/**
 * API response shapes — mirror the FastAPI backend (app/api/v1/*).
 * Kept hand-written and minimal; only fields the UI consumes.
 */

export type AuthMe = {
  username: string;
  role: string;
};

export type LoginResponse = {
  access_token: string;
  token_type: string;
};

export type HealthResponse = {
  status: string;
};

/** Standard list envelope returned by paginated endpoints. */
export type Paginated<T> = {
  items: T[];
  total: number;
  limit: number;
  offset: number;
};

// --- Dashboard ---

export type DashboardMetrics = {
  total_applications: number;
  responses_received: number;
  interviews_scheduled: number;
  response_rate: number;
};

export type ApplicationsOverTimePoint = {
  day: string;
  label: string;
  applications: number;
};

export type StatusBreakdownSlice = {
  name: string;
  value: number;
};

export type DashboardGlance = {
  total_applications: number;
  funnel: StatusBreakdownSlice[];
  other_stages: number;
  responses_received: number;
  response_rate: number;
  this_week: number;
  last_week: number;
  last_applied_on: string | null;
  days_since_last_application: number | null;
  stale_days: number;
  stale_applications: number;
};

export type RoleTitleCount = {
  title: string;
  applications: number;
};

export type RoleGroupBreakdown = {
  id: string;
  label: string;
  applications: number;
  titles: RoleTitleCount[];
};

export type RoleBreakdown = {
  groups: RoleGroupBreakdown[];
};

export type RecentApplication = {
  company: string;
  role: string;
  status: string;
  date_applied: string;
};

// --- Applications ---

export type Company = {
  id: number;
  name: string;
  domain?: string | null;
};

export type Application = {
  id: number;
  company_id: number;
  position: string;
  stage: string;
  applied_date: string;
  last_updated: string;
  notes?: string | null;
  company?: Company | null;
};

export type JobEventType =
  | "interview"
  | "assessment"
  | "application_due"
  | "task_due"
  | "other";

export type JobEvent = {
  id: number;
  application_id: number;
  company: string;
  title: string;
  event_type: JobEventType;
  start_or_due: string;
  end_at: string | null;
  duration_minutes: number | null;
  notes: string | null;
  link: string | null;
  source: "manual" | "mcp";
  created_at: string;
  updated_at: string;
};

export type JobEventWrite = {
  application_id: number;
  event_type: JobEventType;
  start_or_due: string;
  end_at?: string | null;
  duration_minutes?: number | null;
  notes?: string | null;
  link?: string | null;
};

export type ApplicationUpdate = {
  stage?: string;
  notes?: string | null;
  company_name?: string;
  position?: string;
};

// --- Emails ---

export type ReviewCandidate = {
  kind: "application" | "suggestion";
  id: number;
  company: string;
  title: string;
  applied_date: string | null;
};

export type EmailRow = {
  id: number;
  message_id: string | null;
  uid: string;
  sender: string;
  subject: string | null;
  received_date: string;
  created_at: string;
  is_application: boolean | null;
  detected_company: string | null;
  detected_position: string | null;
  detected_stage: string | null;
  confidence: string | null;
  needs_review: boolean | null;
  application_id?: number | null;
  review_candidates?: {
    application_ids: number[];
    suggestion_ids: number[];
    candidates?: ReviewCandidate[];
  } | null;
};

export type EmailDetail = EmailRow & {
  body: string | null;
};

export type PromoteRequest = {
  company_name?: string;
  position?: string;
  stage?: string;
};

export type PromoteResponse = {
  email_id: number;
  application_id: number | null;
  created: boolean;
  company_name: string;
  position: string;
  stage: string;
  needs_review?: boolean;
  review_candidates?: {
    application_ids: number[];
    suggestion_ids: number[];
  } | null;
};

export type LinkEmailRequest = {
  application_id?: number;
  suggestion_id?: number;
};

export type NotRelevantResponse = EmailRow & {
  previous_is_application: boolean;
};

export type NotRelevantUndo = {
  emailId: number;
  is_application: boolean;
  email: EmailRow;
};

// --- Jobs / stats ---

export type JobTriggerResponse = {
  job_id: string;
  status: string;
};

export type JobStatus = {
  job_id: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  emails_fetched: number;
  emails_saved: number;
  applications_found: number;
  error_message: string | null;
};

export type SystemStats = {
  total_emails_processed: number;
  job_related_emails: number;
  worker_last_ran_at: string | null;
  worker_run_count_7d: number;
};

export type WorkerLimitResponse = {
  max_emails_per_run: number;
  source: string;
};

// --- Job finder ---

export type JobSuggestion = {
  id: number;
  title: string;
  company: string;
  pay: string | null;
  requirements_summary: string;
  apply_url: string;
  /** 0-100. Null means not scored. 0 is a real low score. */
  importance_score: number | null;
};

export type FindJobsResponse = {
  added: JobSuggestion[];
  skipped_existing: number;
};

// Hand-written mirrors of backend/models/schemas.py — keep in sync.
export interface User {
  id: string;
  name: string;
  email: string;
  default_signature: string;
  created_at: string;
}

export interface WorkspaceUpdate {
  default_signature?: string;
  apply_signature_to_all_inboxes?: boolean;
}

export interface LeadHistoryMessage {
  id: string;
  step_index: number;
  variant: "a" | "b";
  subject: string;
  body: string;
  sender_email: string;
  sender_from_name: string;
  sent_at: string;
  opened_at: string | null;
  open_count: number;
  clicked_at: string | null;
  click_count: number;
  replied_at: string | null;
  bounced: boolean;
  unsubscribed: boolean;
}

export interface LeadHistory {
  lead: {
    id: string;
    email: string;
    first_name: string;
    last_name: string;
    company: string;
    title: string;
    status: string;
    current_step: number;
    next_send_at: string | null;
  };
  messages: LeadHistoryMessage[];
}

export type SenderStatus = "active" | "error" | "paused" | "demo";
export type EmailProvider = "google" | "microsoft" | "other" | "unknown";
export type ProviderMatching = "off" | "prefer" | "strict";

export interface SenderIn {
  email: string;
  from_name: string;
  smtp_host: string;
  smtp_port: number;
  smtp_security: "ssl" | "starttls" | "none";
  smtp_user: string;
  smtp_pass: string;
  imap_host: string;
  imap_port: number;
  imap_user: string;
  imap_pass: string;
  daily_limit: number;
  signatures: string[];
}

export interface SenderUpdate {
  from_name?: string;
  daily_limit?: number;
  status?: "active" | "paused";
  guardrail_enabled?: boolean;
  signatures?: string[];
}

export interface DnsAuthDomain {
  domain: string; inboxes: number; overall: string;
  spf: string; dkim: string; dmarc: string; mx: string;
  details: Record<string, string>;
}

export interface Sender {
  id: string;
  auth_type?: "smtp" | "google_oauth" | string;
  provider?: EmailProvider;
  email: string;
  from_name: string;
  smtp_host: string;
  smtp_port: number;
  smtp_security: string;
  imap_host: string;
  imap_port: number;
  daily_limit: number;
  effective_limit: number;
  ramp_enabled?: boolean;
  signatures: string[];
  sending_health: number;
  bounce_rate_14d: number;
  reply_rate_14d: number;
  sent_14d: number;
  status: SenderStatus;
  last_error: string;
  sent_today: number;
  sent_total: number;
  reply_count: number;
  last_synced_at: string | null;
  guardrail_enabled?: boolean;
  guardrail_status?: string;
  guardrail_reason?: string;
  guardrail_rest_until?: string | null;
  guardrail_bounce_rate_14d?: number;
  guardrail_complaint_rate_14d?: number;
  imap_auth_failures?: number;
  imap_next_retry_at?: string | null;
  created_at: string;
}

export interface ConnectionTest {
  smtp_ok: boolean;
  smtp_error: string;
  imap_ok: boolean;
  imap_error: string;
}

export type CampaignStatus = "draft" | "active" | "paused" | "completed";

export interface Step {
  id: string;
  subject: string;
  subject_b: string;
  ab_winner: "a" | "b" | null;
  body: string;
  body_b: string;
  delay_days: number;
  preheader: string;
  track_opens: boolean | null;
  track_clicks: boolean | null;
}

export interface StatTotals {
  leads: number;
  contacted: number;
  sent: number;
  followups_sent: number;
  opened: number;
  clicked: number;
  replied: number;
  bounced: number;
  unsubscribed: number;
  open_rate: number;
  click_rate: number;
  reply_rate: number;
  positive_replied?: number;
  positive_reply_rate?: number;
  bounce_rate: number;
}

export interface Campaign {
  id: string;
  name: string;
  status: CampaignStatus;
  steps: Step[];
  sender_ids: string[];
  daily_limit: number;
  track_opens: boolean;
  track_clicks: boolean;
  stop_on_reply: boolean;
  include_unsubscribe: boolean;
  custom_fields: string[];
  send_days: number[];
  timezone: string;
  use_lead_timezone: boolean;
  random_start_minutes: number;
  gap_min_minutes: number;
  gap_max_minutes: number;
  send_start_hour: number;
  send_end_hour: number;
  plain_text_only: boolean;
  smart_subject: boolean;
  extra_jitter_minutes: number;
  followup_priority: number;
  provider_matching: ProviderMatching;
  inbox_guardrail_enabled?: boolean;
  guardrail_bounce_rate_pct?: number;
  guardrail_complaint_rate_pct?: number;
  guardrail_min_sent?: number;
  guardrail_rest_days?: number;
  domain_daily_cap?: number;
  volume_variation_enabled?: boolean;
  volume_variation_pct?: number;
  friday_light_enabled?: boolean;
  holiday_country?: "US" | "UK" | "IN" | "none";
  skip_holidays?: boolean;
  next_holiday?: string;
  positive_draft_enabled?: boolean;
  created_at: string;
  launched_at: string | null;
  stats: StatTotals;
  progress: number;
}

export type CampaignUpdate = Partial<
  Pick<Campaign, "name" | "steps" | "sender_ids" | "daily_limit" | "track_opens" | "track_clicks" | "stop_on_reply" | "include_unsubscribe" | "send_days" | "timezone" | "use_lead_timezone" | "gap_min_minutes" | "gap_max_minutes" | "random_start_minutes" | "send_start_hour" | "send_end_hour" | "plain_text_only" | "smart_subject" | "extra_jitter_minutes" | "followup_priority" | "provider_matching" | "inbox_guardrail_enabled" | "guardrail_bounce_rate_pct" | "guardrail_complaint_rate_pct" | "guardrail_min_sent" | "guardrail_rest_days" | "domain_daily_cap" | "volume_variation_enabled" | "volume_variation_pct" | "friday_light_enabled" | "holiday_country" | "skip_holidays" | "positive_draft_enabled">
>;

// --- AI Rewrite --------------------------------------------------------
export type RewriteTone = "professional" | "casual" | "friendly" | "direct";
export type RewriteGoal = "cold_intro" | "followup" | "breakup";
export type RewriteLength = "short" | "medium";

export interface BusinessProfile {
  website: string;
  company_summary: string;
  services: string[];
  ideal_customers: string[];
  value_propositions: string[];
  proof_points: string[];
}

export interface RewriteRequest {
  step: { subject: string; subject_b: string; body: string; preheader: string };
  tone: RewriteTone;
  goal: RewriteGoal;
  length: RewriteLength;
  product?: string;
  audience?: string;
  business_profile?: BusinessProfile;
  selected_service?: string;
  component?: "full_email" | "opener" | "body" | "cta" | "followup_sequence";
  custom_instructions?: string;
  example_script?: string;
  followup_context?: string;
  followup_count?: number;
}

export interface RewriteResponse {
  subject: string;
  body: string;
  preheader: string;
  followups?: { subject: string; body: string; preheader: string }[];
}

export type LeadStatus = "pending" | "in_progress" | "completed" | "replied" | "bounced" | "unsubscribed";

export interface LeadIn {
  email: string;
  first_name: string;
  last_name: string;
  company: string;
  title: string;
  timezone: string;
  custom: Record<string, string>;
}

export interface Lead extends LeadIn {
  email_status?: string;
  email_risk_flags?: string[];
  email_provider?: EmailProvider;
  id: string;
  campaign_id: string;
  status: LeadStatus;
  current_step: number;
  next_send_at: string | null;
  last_sent_at: string | null;
  opened: boolean;
  clicked: boolean;
  created_at: string;
}

export interface LeadImportResult {
  added: number;
  skipped: number;
  skipped_duplicates?: number;
  skipped_cross_campaign?: number;
  skipped_suppressed?: number;
  skipped_invalid?: number;
  verified?: number;
  risky?: number;
  verification_unavailable?: boolean;
  provider_google?: number;
  provider_microsoft?: number;
  provider_other?: number;
  provider_unknown?: number;
  free_checked?: number;
  free_risky?: number;
  skipped_no_mx?: number;
  timezone_inferred?: number;
}

export interface SeriesPoint {
  date: string;
  sent: number;
  opened: number;
  clicked: number;
  replied: number;
}

export interface VariantStat {
  variant: "a" | "b";
  subject: string;
  body_preview: string;
  sent: number;
  opened: number;
  open_rate: number;
  replied: number;
  reply_rate: number;
}

export interface StepStat {
  step: number;
  subject: string;
  sent: number;
  opened: number;
  clicked: number;
  replied: number;
  ab_winner: "a" | "b" | null;
  variants: VariantStat[];
}

export interface CampaignRow {
  id: string;
  name: string;
  status: CampaignStatus;
  stats: StatTotals;
}

export interface Analytics {
  totals: StatTotals;
  series: SeriesPoint[];
  campaigns: CampaignRow[];
  steps: StepStat[];
}

export type ThreadLabel = "none" | "interested" | "meeting_booked" | "not_interested" | "out_of_office" | "wrong_person";

export interface Thread {
  id: string;
  lead_id: string;
  campaign_id: string;
  campaign_name: string;
  sender_id: string;
  sender_email: string;
  contact_email: string;
  contact_name: string;
  company: string;
  subject: string;
  snippet: string;
  last_at: string;
  unread: boolean;
  label: ThreadLabel;
  suggested_reply?: string;
  suggested_reply_at?: string | null;
}

export interface ThreadMessage {
  id: string;
  direction: "in" | "out";
  from_email: string;
  to_email: string;
  subject: string;
  body: string;
  at: string;
  kind: "campaign" | "reply" | "manual";
  opened_at?: string | null;
  open_count?: number;
  last_opened_at?: string | null;
  tracking_enabled?: boolean;
}

export interface ThreadDetail {
  thread: Thread;
  messages: ThreadMessage[];
}

export interface InboxCounts {
  all: number;
  unread: number;
  interested: number;
  meeting_booked: number;
  not_interested: number;
  out_of_office: number;
  wrong_person: number;
}

export interface SyncResult {
  new_replies: number;
  errors: string[];
}

export type NotificationLabel = "new_reply" | ThreadLabel;

export interface Notification {
  id: string;
  thread_id: string;
  label: ThreadLabel;
  contact_name: string;
  company: string;
  snippet: string;
  campaign_name: string;
  created_at: string;
  read: boolean;
}

export interface NotificationList {
  items: Notification[];
  unread: number;
}

export interface CampaignLive {
  capacity_used_pct: number;
  sent_today: number;
  daily_capacity: number;
  active_sequences: number;
  sent_last_30m: number;
  next_email_at: string | null;
  next_note: string;
}

export interface ActivityItem {
  id: string;
  sent_at: string;
  campaign_id: string;
  campaign_name: string;
  sender_email: string;
  to_email: string;
  lead_name: string;
  subject: string;
  step: number;
  variant: string;
  opened: boolean;
  open_count: number;
  clicked: boolean;
  replied: boolean;
  bounced: boolean;
}

export interface InboxSchedule {
  id: string;
  email: string;
  status: SenderStatus;
  sent_today: number;
  effective_limit: number;
  last_sent_at: string | null;
  next_available_at: string | null;
}

export interface UpcomingSend {
  lead_email: string;
  lead_name: string;
  campaign_id: string;
  campaign_name: string;
  step: number;
  due_at: string | null;
}

export interface ActivityData {
  items: ActivityItem[];
  inboxes: InboxSchedule[];
  upcoming: UpcomingSend[];
  sent_last_hour: number;
}

export interface SeedInbox { id: string; email: string; label: string; provider: EmailProvider; created_at: string; }
export interface PlacementResult {
  id: string; run_id: string; sender_id: string; sender_email: string; sender_domain: string;
  sender_provider: string; seed_id: string; seed_email: string; seed_provider: string;
  subject: string; result: "inbox" | "spam" | "missing" | "pending"; error: string;
  sent_at: string; marked_at: string | null;
}

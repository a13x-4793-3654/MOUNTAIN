import { getJson } from "./client";

export interface EmergencyMonitorEvent {
  id: string;
  source: "sign_ins" | "directory_audits";
  source_id: string;
  occurred_at: string;
  observed_at: string;
  activity: string;
  outcome: string;
  actor: string | null;
  ip_address: string | null;
  app_display_name: string | null;
}

export interface EmergencyMonitorNotification {
  id: string;
  event_id: string;
  channel: "email" | "teams_email";
  recipient: string;
  status: "pending" | "retrying" | "accepted" | "failed";
  attempts: number;
  last_attempt_at: string | null;
  accepted_at: string | null;
  last_error_code: string | null;
  next_attempt_at: string | null;
  created_at: string;
}

export interface EmergencyMonitorSnapshot {
  initialized: boolean;
  enabled: boolean;
  collection_status: "disabled" | "not_started" | "healthy" | "stale" | "error";
  last_cycle_at: string | null;
  last_success_at: string | null;
  last_error_code: string | null;
  coverage_warning_code: string | null;
  coverage_gap_since: string | null;
  target_user_id: string | null;
  target_upn: string | null;
  poll_interval_seconds: number;
  retention_years: number;
  coverage: ("interactive_signins" | "directory_audits")[];
  notifications_enabled: boolean;
  sender: string | null;
  recipients: { email: string | null; teams_email: string | null };
  notification_status: "disabled" | "not_started" | "healthy" | "degraded";
  pending_notifications: number;
  failed_notifications: number;
  oldest_pending_at: string | null;
  event_total: number;
  notification_total: number;
  events_offset: number;
  notifications_offset: number;
  page_size: number;
  events: EmergencyMonitorEvent[];
  notifications: EmergencyMonitorNotification[];
}

export function fetchEmergencyMonitor(eventsOffset: number, notificationsOffset: number, signal: AbortSignal) {
  const query = new URLSearchParams({
    events_offset: String(eventsOffset),
    notifications_offset: String(notificationsOffset),
    limit: "25",
  });
  return getJson<EmergencyMonitorSnapshot>(`/api/admin/emergency-monitor?${query}`, signal);
}

"""Opt-in, production-only emergency-account monitoring.

Collection covers v1.0 interactive sign-ins and directory audits with explicit
user references, not every noninteractive sign-in or global policy change.
The 24-hour overlapping scan is finite: later arrivals can be missed. Initial
activation backfills that interval and can notify. Events collected with sending
disabled never acquire notifications later. Intentionally queued notifications
are paused while sending is disabled, then resume when enabled.

Provider retention is not discoverable with this reader's approved permissions.
A collection interruption exceeding 24 hours or an expired paging cursor therefore
records a conservative, source-specific coverage-unverified warning. Successful
replay cannot establish that already expired provider records were absent. The
warning survives restarts and completed scans for one year after the latest gap;
there is no automatic acknowledgement or browser reset. It is exposed separately
from current collection errors and freshness: successful completed scans advance
last_success_at and can restore current health without erasing the historical gap.

Email and Teams channel-email notifications use independent, at-least-once
outboxes. A timeout or crash after sending can cause duplicate remote messages.
HTTP 202 means accepted by Graph, not delivered to email or posted to Teams.
"""

POLL_SECONDS = 300
FRESH_SECONDS = 900
LOOKBACK_HOURS = 24
SOURCES = ("sign_ins", "directory_audits")
COVERAGE = ["interactive_signins", "directory_audits"]

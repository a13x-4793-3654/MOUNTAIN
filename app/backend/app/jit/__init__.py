"""Just-in-time elevation of Microsoft Entra directory roles (opt-in, production only).

The web API never holds a credential that can assign directory roles. It records
definitions, requests and approvals together with the Entra-issued step-up access
tokens (authentication context with phishing-resistant re-authentication) that
authorised them. A separate, non-public worker with a certificate credential
re-verifies that evidence independently, attests definitions with a key the API
never sees, creates only the assignments it records and removes only those.
"""

POLL_SECONDS = 20
RECONCILE_SECONDS = 300
CATALOG_SECONDS = 6 * 3600
POLICY_CHECK_SECONDS = 300
HEARTBEAT_FRESH_SECONDS = 120
# Evidence tokens must still be recent when the worker acts on them.
ACTIVATION_GRACE_SECONDS = 1800
CLOCK_SKEW_SECONDS = 300
# A failed removal becomes an alert once it is this late.
REMOVAL_ALERT_SECONDS = 300
# After the worker's own delete, directory listings may still show the assignment briefly.
REMOVAL_GRACE_SECONDS = 600
MIN_MINUTES = 15
HARD_MAX_MINUTES = 24 * 60
MAX_ROLES_PER_DEFINITION = 10
MAX_EXCLUDE_GROUPS = 10
GLOBAL_ADMINISTRATOR = "62e90394-69f5-4237-9190-012177145e10"
PRIVILEGED_ROLE_ADMINISTRATOR = "e8611ab8-c189-46e8-94e1-60213ab1f814"
# Always watched for out-of-band assignments, even without a definition.
ALWAYS_MONITORED_ROLES = (GLOBAL_ADMINISTRATOR, PRIVILEGED_ROLE_ADMINISTRATOR)

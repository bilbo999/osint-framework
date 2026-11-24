// Constants that mirror config/settings.yaml (the frontend cannot read the YAML).
/** settings.yaml: execution.progress_poll_interval_seconds (2 s). */
export const PROGRESS_POLL_INTERVAL_MS = 2000;
/** settings.yaml: security.csrf_header_name. */
export const CSRF_HEADER = "X-CSRF-Token";
/** `<security.session_cookie_name>_csrf`: readable copy of the CSRF token (the session cookie is HttpOnly). */
export const CSRF_COOKIE = "osint_session_csrf";
export const FINDINGS_PAGE_SIZE = 25;

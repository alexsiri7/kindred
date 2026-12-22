/**
 * Encode a UUID for use as one segment of an API path.
 *
 * A UUID passes through unchanged. Anything else is encoded twice, because the
 * server decodes the path once before routing: a `/` visible at that point can
 * redirect the request to another endpoint. `encodeURIComponent` leaves `.`
 * alone, and URL parsers resolve `.` and `..` even as `%2E`, so dots are
 * escaped here too. The server then rejects the value as a malformed id.
 */
export function pathSegment(id: string): string {
  return encodeURIComponent(encodeURIComponent(id).replaceAll('.', '%2E'))
}

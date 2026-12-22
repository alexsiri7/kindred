/**
 * Encode a value as exactly one segment of an API path.
 *
 * `encodeURIComponent` leaves `.` and `..` alone, and URL parsers resolve them
 * even as `%2E`. Those two are encoded twice, so the server gets an id it
 * rejects instead of the browser requesting a different endpoint.
 */
export function pathSegment(value: string): string {
  if (value === '.' || value === '..') return value.replaceAll('.', '%252E')
  return encodeURIComponent(value)
}

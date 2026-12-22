import type { Breadcrumb, BrowserOptions, ErrorEvent, Event, Exception } from '@sentry/react'

// The privacy page promises Sentry gets "only error stack traces and request
// metadata", so events are rebuilt from allowlists: anything not listed is
// dropped, including exception messages (API errors echo what was submitted)
// and query strings (they carry search text and sign-in codes).

type Span = Parameters<NonNullable<BrowserOptions['beforeSendSpan']>>[0]
type TransactionEvent = Parameters<NonNullable<BrowserOptions['beforeSendTransaction']>>[0]

const EVENT_KEYS = [
  'event_id',
  'type',
  'timestamp',
  'start_timestamp',
  'platform',
  'level',
  'environment',
  'release',
  'sdk',
  'debug_meta',
  'measurements',
  'transaction_info',
  'sdkProcessingMetadata',
  'spans',
  'breadcrumbs',
]
const TRACE_KEYS = ['trace_id', 'span_id', 'parent_span_id', 'op', 'status', 'origin']
const SPAN_DATA_KEYS = [
  'sentry.op',
  'sentry.origin',
  'sentry.source',
  'sentry.sample_rate',
  'http.method',
  'http.request.method',
  'http.response.status_code',
  'type',
]
const BREADCRUMB_CATEGORIES = ['fetch', 'xhr', 'navigation']

function stripUrl(text: string): string {
  return text.replace(/[?#]\S*/g, '')
}

function pick<T extends object>(source: T, keys: readonly string[]): Partial<T> {
  return Object.fromEntries(
    Object.entries(source).filter(([key]) => keys.includes(key)),
  ) as Partial<T>
}

function scrubBreadcrumb(crumb: Breadcrumb): Breadcrumb | null {
  if (!BREADCRUMB_CATEGORIES.includes(crumb.category ?? '')) return null
  const data: Record<string, unknown> = pick(crumb.data ?? {}, ['method', 'status_code'])
  for (const key of ['url', 'from', 'to']) {
    const url: unknown = crumb.data?.[key]
    if (typeof url === 'string') data[key] = stripUrl(url)
  }
  return { ...pick(crumb, ['type', 'category', 'level', 'timestamp']), data }
}

function scrubSpan(span: Span): Span {
  return {
    ...span,
    description: span.description && stripUrl(span.description),
    data: pick(span.data ?? {}, SPAN_DATA_KEYS),
  }
}

function scrubException({ type, mechanism, stacktrace }: Exception): Exception {
  return {
    type,
    mechanism: mechanism && { type: mechanism.type, handled: mechanism.handled },
    stacktrace: stacktrace && {
      frames: stacktrace.frames?.map((frame) => ({
        ...pick(frame, ['function', 'lineno', 'colno', 'in_app']),
        filename: frame.filename && stripUrl(frame.filename),
      })),
    },
  }
}

// `spans` and `breadcrumbs` pass through: their own hooks scrub them.
function scrubEvent(event: Event): Event {
  const scrubbed: Event = pick(event, EVENT_KEYS)
  if (event.transaction) scrubbed.transaction = stripUrl(event.transaction)
  if (event.request?.url) scrubbed.request = { url: stripUrl(event.request.url) }
  if (event.exception?.values) {
    scrubbed.exception = { values: event.exception.values.map(scrubException) }
  }
  const trace = event.contexts?.trace
  if (trace) {
    scrubbed.contexts = {
      trace: {
        ...pick(trace, TRACE_KEYS),
        trace_id: trace.trace_id,
        span_id: trace.span_id,
        data: pick(trace.data ?? {}, SPAN_DATA_KEYS),
      },
    }
  }
  return scrubbed
}

export const scrubOptions = {
  sendDefaultPii: false,
  beforeSend: (event) => scrubEvent(event) as ErrorEvent,
  beforeSendTransaction: (event) => scrubEvent(event) as TransactionEvent,
  beforeSendSpan: scrubSpan,
  beforeBreadcrumb: scrubBreadcrumb,
} satisfies BrowserOptions

import { isRouteErrorResponse } from 'react-router';
import { ApiError } from './api';
import { filterSecrets, filterStrings } from './url-secrets';

export type ErrorReporting = {
  dsn: string;
  environment: string;
  release?: string;
  traces: number;
};
type Sentry = typeof import('@sentry/browser');

/** A failed request is shown to the visitor, and Django reports its own errors. */
export const expected = (error: unknown) =>
  error instanceof ApiError || (isRouteErrorResponse(error) && error.status < 500);

// Errors from before the SDK has loaded wait here.
const early: unknown[] = [];
let sentry: Promise<Sentry> | undefined;
// Set once the first page has a name, so that every report carries one.
let ready: Sentry | undefined;

export function reportError(error: unknown) {
  if (expected(error)) return;
  if (ready) ready.captureException(error);
  else if (early.length < 10) early.push(error);
}
function onEarlyError(event: ErrorEvent | PromiseRejectionEvent) {
  reportError('reason' in event ? event.reason : event.error);
}
// Listen from the start, before the page is interactive. Without a DSN nothing leaves the page.
if (typeof window !== 'undefined') {
  window.addEventListener('error', onEarlyError);
  window.addEventListener('unhandledrejection', onEarlyError);
}

/** Send errors, traces and a masked replay of the session around each error, as EvalAI does today. */
export function startErrorReporting({ dsn, environment, release, traces }: ErrorReporting) {
  if (sentry) return;
  const loading = import('@sentry/browser').then((sdk) => {
    // A replay records the page's address where no option reaches it. Links with a secret
    // open from an email as a new page load, so those page loads are not recorded.
    const secret = filterSecrets(window.location.href) !== window.location.href;
    sdk.init({
      dsn,
      environment,
      release,
      integrations: [
        // Pages are named after their route, not an address with challenge and submission IDs.
        sdk.browserTracingIntegration({ instrumentPageLoad: false, instrumentNavigation: false }),
        ...(secret ? [] : [sdk.replayIntegration()]),
      ],
      beforeSend: (event, hint) => (expected(hint.originalException) ? null : filterStrings(event)),
      beforeSendSpan: (span) => filterStrings(span),
      tracesSampleRate: traces,
      // The web server does not pass trace headers on.
      tracePropagationTargets: [],
      replaysSessionSampleRate: 0,
      replaysOnErrorSampleRate: 1,
    });
    window.removeEventListener('error', onEarlyError);
    window.removeEventListener('unhandledrejection', onEarlyError);
    return sdk;
  });
  // An ad blocker can stop the SDK. The site works without it.
  loading.catch(() => {});
  sentry = loading;
}

/** Trace the page load and each later navigation under its route's name. */
export function enterRoute(name: string) {
  void sentry
    ?.then((sdk) => {
      const client = sdk.getClient();
      if (!client) return;
      const span = { name, attributes: { 'sentry.segment.name.source': 'route' as const } };
      sdk.getCurrentScope().setTransactionName(name);
      if (ready) {
        sdk.startBrowserTracingNavigationSpan(client, { ...span, op: 'navigation' });
        return;
      }
      sdk.startBrowserTracingPageLoadSpan(client, span);
      ready = sdk;
      for (const error of early.splice(0)) reportError(error);
    })
    .catch(() => {});
}

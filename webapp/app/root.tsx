import { useState, useEffect, type ReactNode } from 'react';
import {
  Links,
  Meta,
  Outlet,
  Scripts,
  ScrollRestoration,
  useLoaderData,
  useLocation,
  useMatches,
  useRouteError,
  useRouteLoaderData,
  type LoaderFunctionArgs,
} from 'react-router';
import { QueryClientProvider } from '@tanstack/react-query';
import { cache, createCache, watchSession } from './lib/api';
import { reportError } from './lib/errors';
import { visitor } from './lib/visitor.server';
import { CookiePreferences } from './ui/common';
import { Reporting } from './ui/reporting';
import './styles.css';
export function loader({ context }: LoaderFunctionArgs) {
  const { origin, guest, reporting } = context.get(visitor);
  return { origin, guest, reporting };
}
export const shouldRevalidate = () => false;
export function Layout({ children }: { children: ReactNode }) {
  // The error page uses this layout too, possibly without the loader's data.
  const settings = useRouteLoaderData<typeof loader>('root')?.reporting;
  return (
    <html lang="en">
      <head>
        <meta charSet="utf-8" />
        <meta name="viewport" content="width=device-width, initial-scale=1" />
        <link rel="icon" href="/mark.png" />
        <Meta />
        <Links />
      </head>
      <body>
        {children}
        {settings && <Reporting {...settings} />}
        <ScrollRestoration />
        <Scripts />
      </body>
    </html>
  );
}
function Startup() {
  return (
    <div className="startup" role="status">
      <title>EvalAI</title>
      <img src="/mark.png" width="45" alt="EvalAI" />
      Loading…
    </div>
  );
}
export function ErrorBoundary() {
  const error = useRouteError();
  useEffect(() => reportError(error), [error]);
  return (
    <main className="empty">
      <title>Unable to load · EvalAI</title>
      <h1>We couldn’t load this page</h1>
      <p>Try again, or return to challenges.</p>
      <a className="btn" href="/web/challenges/list">
        Browse challenges
      </a>
    </main>
  );
}
export default function App() {
  const { pathname, hash } = useLocation();
  const { guest } = useLoaderData<typeof loader>();
  // Only public pages for signed-out visitors arrive rendered. A form such as
  // sign-in must wait for its script, or the browser could submit it in the URL.
  const matches = useMatches();
  const rendered =
    guest && matches.some((m) => (m.handle as { public?: boolean } | undefined)?.public);
  const [client] = useState(() => (typeof window === 'undefined' ? createCache() : cache));
  const [ready, setReady] = useState(false);
  useEffect(watchSession, []);
  useEffect(() => setReady(true), []);
  useEffect(() => {
    if (!hash) window.scrollTo(0, 0);
  }, [pathname, hash]);
  if (!ready && !rendered) return <Startup />;
  return (
    <QueryClientProvider client={client}>
      <a className="skip" href="#page">
        Skip to content
      </a>
      <Outlet />
      {ready && <CookiePreferences />}
    </QueryClientProvider>
  );
}

import { useEffect } from 'react';
import { useLocation, useMatches } from 'react-router';
import { countVisit } from '../lib/analytics';
import { enterRoute, startErrorReporting, type ErrorReporting } from '../lib/errors';
import { useCookieChoice } from './common';

export type ReportingSettings = { errors?: ErrorReporting; analytics?: string };

/** Error reports and visit counts. The server leaves out whichever is not configured. */
export function Reporting({ errors, analytics }: ReportingSettings) {
  const { pathname } = useLocation();
  const route = useMatches().at(-1)?.id ?? 'unknown';
  const accepted = useCookieChoice() === 'Accepted';
  useEffect(() => {
    if (errors) startErrorReporting(errors);
  }, [errors]);
  useEffect(() => {
    if (errors) enterRoute(route);
  }, [errors, route, pathname]);
  useEffect(() => {
    if (analytics) countVisit(analytics, accepted);
  }, [analytics, accepted, pathname]);
  return null;
}

/** The browser can use these methods only. The full Django API remains separate. */
const routes = [];
const list = 'page offset';
function allow(verbs, pattern, query = '', uploads = false) {
  const regex = new RegExp('^/api/' + pattern.replaceAll(':id', '[1-9][0-9]{0,9}') + '$');
  routes.push({
    regex,
    verbs: verbs.split(' '),
    params: new Set(query.split(' ').filter(Boolean)),
    uploads,
  });
}
allow('GET', 'health/');
allow('GET', 'auth/session/');
allow('GET PATCH', 'auth/user/');
allow(
  'POST',
  'auth/(?:login|logout|registration|registration/verify-email|password/(?:reset|change|reset/confirm))/',
);
allow('GET', 'accounts/user/get_auth_token');
allow(
  'POST',
  'accounts/user/(?:refresh_auth_token|disable|resend_email_verification/|update_email/)',
);
allow('GET', 'web/team/', list);
allow('GET', 'challenges/featured/', list);
allow('GET', 'challenges/challenge/all/approved/public', list);
allow('GET', 'next/hosted/', list);
allow('GET', 'next/catalog/(?:featured/)?', list);
allow('GET', 'challenges/challenge/:id/', list);
allow(
  'GET',
  'challenges/challenge/:id/(?:challenge_phase|get_participant_teams/|sponsors/|prizes/)',
  list,
);
allow('GET', 'challenges/:id/get_worker_logs/');
allow('POST', 'challenges/:id/');
allow('POST', 'challenges/challenge/:id/participant_team/:id');
allow('POST', 'challenges/:id/send-invitation/');
allow('GET PATCH', 'challenges/[A-Za-z0-9_-]{1,200}/accept-invitation/');
allow('GET POST', 'participants/participant_team', list);
allow('PATCH', 'participants/participant_team/:id');
allow('POST', 'participants/participant_team/:id/invite');
allow('DELETE', 'participants/remove_self_from_participant_team/:id');
allow('GET', 'hosts/challenge_host_team/', list);
allow('POST', 'hosts/create_challenge_host_team');
allow('PATCH', 'hosts/challenge_host_team/:id');
allow('POST', 'hosts/challenge_host_teams/:id/invite');
allow('DELETE', 'hosts/remove_self_from_challenge_host/:id');
allow('GET', 'jobs/:id/remaining_submissions/');
allow('GET', 'analytics/challenge/:id/(?:participant|team)/count');
allow(
  'GET',
  'analytics/challenge/:id/challenge_phase/:id/(?:analytics|last_submission_datetime_analysis/)',
);
allow('GET', 'analytics/challenges/:id/download_all_participants/', 'output');
allow('GET', 'next/(?:verified|index)/');
allow('GET PATCH', 'next/notifications/');
allow('POST', 'next/contact/');
allow('GET', 'next/submission-files/', 'submission field bucket key');
allow('POST', 'next/teams/:id/create/', '', true);
const c = 'next/challenges/:id/';
allow('GET', c + '(?:schedule|activity|cover|teams/counts|entries/counts)/');
allow('GET', c + 'phases/:id/history/', 'scope team method status entry page');
allow('GET', c + 'rankings/:id/', 'include_private metric');
allow('GET POST', c + '(?:announcements|runs|runs/:id)/');
allow('GET POST', c + 'topics/', 'q page sort phase');
allow('GET POST PATCH DELETE', c + 'topics/:id/');
allow('DELETE', c + 'topics/:id/replies/:id/');
allow('GET PATCH DELETE', c + 'settings/');
allow('POST', c + 'request-approval/');
allow('POST', c + 'files/', '', true);
allow('POST', c + 'phases/:id/submit/', 'replace', true);
allow('POST', c + 'phases/:id/submit-link/');
allow('POST', c + 'entries/:id/(?:rerun|resume)/');
allow('GET DELETE', c + 'participation/');
allow('PUT', c + 'teams/:id/approval/');
allow('PATCH', c + 'entries/:id/');
allow('GET', c + 'entries/:id/files/[a-z_]+/');

export function originURL(value) {
  const url = new URL(value);
  const local = ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname);
  if (
    (url.protocol !== 'https:' && !(local && url.protocol === 'http:')) ||
    url.username ||
    url.password ||
    url.pathname !== '/' ||
    url.search ||
    url.hash
  ) {
    throw Error('Use a fixed HTTPS origin or an HTTP loopback origin.');
  }
  return url;
}

/** The Compose service name is fixed. Users cannot supply an internal address. */
export function backendURL(backend, container) {
  return container ? new URL('http://django:8000') : originURL(backend);
}

export function validateRoute(url, method, multipart) {
  const route = routes.find((rule) => rule.regex.test(url.pathname));
  if (!route) return 404;
  if (!route.verbs.includes(method)) return 405;
  if (multipart && !route.uploads) return 415;
  const names = new Set();
  for (const [key, value] of url.searchParams) {
    if (!route.params.has(key) || names.has(key) || value.length > 2048 || /[\p{Cc}]/u.test(value))
      return 400;
    names.add(key);
    if (
      ['page', 'offset', 'phase', 'replace', 'submission'].includes(key) &&
      !/^\d{1,9}$/.test(value)
    )
      return 400;
    if (key === 'output' && value !== 'json') return 400;
  }
  return 0;
}

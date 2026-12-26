/**
 * Some EvalAI links hold a secret: the key in an email verification link, the user ID and
 * token in a password reset link, and the key in a challenge invitation, which can set a
 * new account's password. Filter them before any address leaves for another service.
 */
// An address can also appear encoded inside another one, so a slash can be %2F or %252F.
const slash = '(?:/|%(?:25)?2F)';
const part = '(?:(?!%(?:25)?(?:2F|3F|23|26))[^/?#&\\s"\'<>])+';

/** Also match each character percent-encoded. Browsers decode it, but recorded addresses keep it. */
const path = (text: string) =>
  [...text]
    .map((c) => (c === '/' ? slash : '(?:' + c + '|%(?:25)?' + c.charCodeAt(0).toString(16) + ')'))
    .join('');
const rules: [RegExp, string][] = [
  [new RegExp('(' + path('confirm-email/') + ')' + part, 'gi'), '$1[Filtered]'],
  [
    new RegExp('(' + path('password/reset/confirm/') + ')' + part + '(' + slash + ')' + part, 'gi'),
    '$1[Filtered]$2[Filtered]',
  ],
  [new RegExp('(' + path('password/reset/key/') + ')' + part, 'gi'), '$1[Filtered]'],
  [new RegExp('(' + path('accept-invitation/') + ')' + part, 'gi'), '$1[Filtered]'],
  // The API names the invitation first.
  [
    new RegExp(
      '(' + path('challenges/') + ')' + part + '(' + path('/accept-invitation') + ')',
      'gi',
    ),
    '$1[Filtered]$2',
  ],
];
export const filterSecrets = (text: string) =>
  rules.reduce((result, [pattern, replacement]) => result.replace(pattern, replacement), text);

/** Filter every string in an object, such as a Sentry event, in place. */
export function filterStrings<T>(value: T, depth = 0): T {
  if (typeof value === 'string') return filterSecrets(value) as T;
  if (value && typeof value === 'object' && depth < 20) {
    const fields = value as Record<string, unknown>;
    for (const key of Object.keys(fields)) fields[key] = filterStrings(fields[key], depth + 1);
  }
  return value;
}

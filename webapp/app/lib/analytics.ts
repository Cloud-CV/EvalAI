import { filterSecrets } from './url-secrets';

type Tagged = Window & { dataLayer?: unknown[] } & Record<string, unknown>;
let loaded = false;

// Google's tag reads the arguments object itself, not an array.
const gtag: (...values: unknown[]) => void = function () {
  (window as unknown as Tagged).dataLayer!.push(arguments);
};
function forget() {
  // Google sets its cookies on the widest domain that the browser accepts.
  const names = document.cookie.split('; ').map((pair) => pair.split('=')[0]);
  const labels = window.location.hostname.split('.');
  for (const name of names.filter((n) => /^_ga(?:_|$)/.test(n)))
    for (const domain of ['', ...labels.map((_, i) => '; domain=' + labels.slice(i).join('.'))])
      document.cookie = name + '=; max-age=0; path=/' + domain;
}

/** Count a page view, only after the visitor accepts optional cookies. */
export function countVisit(id: string, accepted: boolean) {
  const tagged = window as unknown as Tagged;
  tagged['ga-disable-' + id] = !accepted;
  if (!accepted) {
    if (loaded) forget();
    return;
  }
  // Leave out the query, which can hold search terms and team names, and skip links with a secret.
  const page = window.location.origin + window.location.pathname;
  if (filterSecrets(page) !== page) return;
  if (!loaded) {
    loaded = true;
    tagged.dataLayer = [];
    gtag('js', new Date());
    gtag('config', id, { send_page_view: false, page_location: page });
    const script = document.createElement('script');
    script.async = true;
    script.src = 'https://www.googletagmanager.com/gtag/js?id=' + id;
    document.head.append(script);
  }
  gtag('set', { page_location: page });
  gtag('event', 'page_view', { page_location: page });
}

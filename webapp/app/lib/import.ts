import { ApiError } from './api';

const maxSize = 400 * 1024 * 1024;
const tooBig = () => new ApiError(413, 'Files above 400 MB require the CLI.');
export function validateFile(file: FormDataEntryValue | null, accepted: string) {
  if (!(file instanceof File) || !file.size)
    throw new ApiError(400, 'Choose a nonempty prediction file.');
  if (file.size > maxSize) throw tooBig();
  const allowed = accepted
    .split(',')
    .map((t) => t.trim().toLowerCase())
    .filter(Boolean);
  if (allowed.length && !allowed.some((ext) => file.name.toLowerCase().endsWith(ext)))
    throw new ApiError(400, 'Use one of these formats: ' + allowed.join(', ') + '.');
  return file;
}

function parse(value: string) {
  try {
    return new URL(value);
  } catch {
    throw new ApiError(400, 'Enter a file URL.');
  }
}
const readable = ['https://raw.githubusercontent.com', 'https://storage.googleapis.com'];
/** Most sites do not let another site's page read their files. EvalAI downloads those itself. */
export function readsInBrowser(value: string) {
  const u = parse(value);
  return (
    readable.includes(u.origin) ||
    (u.origin === window.location.origin && u.pathname.startsWith('/examples/'))
  );
}

// Transfer public files from the browser without cookies or server-side URL fetching.
export async function importFile(value: string) {
  const u = parse(value);
  if (!readsInBrowser(value))
    throw new ApiError(400, 'This link can’t be read. Choose a local file instead.');
  const response = await fetch(u, {
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
    redirect: 'error',
    signal: AbortSignal.timeout(60000),
  });
  if (!response.ok || !response.body)
    throw new ApiError(400, 'This link can’t be read. Choose a local file instead.');
  const reader = response.body.getReader();
  let total = 0;
  const parts: BlobPart[] = [];
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.length;
    if (total > maxSize) {
      await reader.cancel();
      throw tooBig();
    }
    parts.push(value);
  }
  return new File(parts, [...u.pathname.split('/')].pop() || 'input');
}

import { JSDOM } from 'jsdom';
import { renderToReadableStream } from 'react-dom/server';
import { type EntryContext, type RouterContextProvider, ServerRouter } from 'react-router';
import { sanitizeWith } from './ui/content';
import { visitor } from './lib/visitor.server';

// The server fills this in for each request.
export { visitor };

// Challenge descriptions pass through the same sanitizer and rules as in the browser.
sanitizeWith(new JSDOM('').window);

export default async function render(
  request: Request,
  status: number,
  headers: Headers,
  context: EntryContext,
  load: RouterContextProvider,
) {
  headers.set('Content-Type', 'text/html; charset=utf-8');
  if (request.method === 'HEAD') return new Response(null, { status, headers });
  const { nonce } = load.get(visitor);
  const body = await renderToReadableStream(
    <ServerRouter context={context} url={request.url} nonce={nonce} />,
    {
      nonce,
      signal: request.signal,
      onError(error) {
        if (!request.signal.aborted) console.error(error);
      },
    },
  );
  // Crawlers and link previews read the first response only, so send complete pages.
  await body.allReady;
  return new Response(body, { status, headers });
}

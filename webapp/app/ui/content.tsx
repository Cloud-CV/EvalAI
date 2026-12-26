import DOMPurify from 'dompurify';
import { useEffect, useMemo, useRef } from 'react';

// DOMPurify needs a DOM. Without this call on the server it throws instead of
// returning HTML that nothing has checked.
let purifier = DOMPurify;
export function sanitizeWith(window: Parameters<typeof DOMPurify>[0]) {
  purifier = DOMPurify(window);
}

export function Content({ html }: { html: string | null | undefined }) {
  const content = useMemo(
    () =>
      purifier.sanitize(html ?? '', {
        ALLOWED_TAGS: [
          'p',
          'br',
          'hr',
          'ul',
          'ol',
          'li',
          'b',
          'strong',
          'a',
          'em',
          'i',
          'u',
          's',
          'blockquote',
          'code',
          'pre',
          'h2',
          'h3',
          'h4',
          'h5',
          'h6',
          'sub',
          'sup',
          'table',
          'tbody',
          'thead',
          'td',
          'tfoot',
          'th',
          'tr',
          'caption',
          'img',
          'span',
          'div',
          'figure',
          'figcaption',
        ],
        ALLOWED_ATTR: ['alt', 'href', 'src', 'title', 'colspan', 'rowspan'],
        ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto):|[/#](?!\/))/i,
        ALLOW_DATA_ATTR: false,
      }),
    [html],
  );
  const target = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const node = target.current;
    if (!node || !/[\\$]/.test(content)) return;
    let active = true;
    Promise.all([import('katex/contrib/auto-render'), import('katex/dist/katex.min.css')])
      .then(([{ default: renderMath }]) => {
        if (active)
          renderMath(node, {
            trust: false,
            throwOnError: false,
            maxSize: 8,
            maxExpand: 500,
            delimiters: [
              { left: '$$', right: '$$', display: true },
              { left: '\\[', right: '\\]', display: true },
              { left: '\\(', right: '\\)', display: false },
              { left: '$', right: '$', display: false },
            ],
          });
      })
      .catch(() => {
        /* The original equation remains readable as text. */
      });
    return () => {
      active = false;
    };
  }, [content]);
  return <div ref={target} className="content" dangerouslySetInnerHTML={{ __html: content }} />;
}

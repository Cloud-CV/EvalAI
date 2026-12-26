import { JSDOM } from 'jsdom';
import { renderToString } from 'react-dom/server';
import { expect, test } from 'vitest';
import { Content, sanitizeWith } from '../app/ui/content';

test('server rendering refuses unchecked HTML and applies the browser rules once configured', () => {
  const html =
    '<h2>Data</h2><img src="x" onerror="alert(1)"><script>alert(2)</script><a href="javascript:alert(3)">Go</a>';
  expect(() => renderToString(<Content html={html} />)).toThrow();
  sanitizeWith(new JSDOM('').window);
  const page = renderToString(<Content html={html} />);
  expect(page).toContain('<h2>Data</h2>');
  expect(page).not.toMatch(/onerror|script|alert/);
});

import type { Page } from '@playwright/test';

// Capture browser enforcement events, including violations caught by a library.
// Record only the directive and resource type, never a URL, query or script text.
export async function policyFailures(page: Page) {
  const failures: string[] = [];
  const prefix = 'EvalAI browser policy: ';
  page.on('console', (message) => {
    if (message.type() === 'debug' && message.text().startsWith(prefix)) {
      failures.push(message.text().slice(prefix.length));
    }
  });
  await page.addInitScript((tag) => {
    document.addEventListener('securitypolicyviolation', (event) => {
      const type = ['eval', 'inline', 'wasm-eval'].includes(event.blockedURI)
        ? event.blockedURI
        : 'resource';
      console.debug(tag + event.violatedDirective + ' ' + type);
    });
  }, prefix);
  return failures;
}

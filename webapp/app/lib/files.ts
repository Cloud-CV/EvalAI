export function download(name: string, blob: Blob) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = name;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}
export function spreadsheet(rows: unknown[][]) {
  const escapeCell = (value: unknown) => {
    const text = String(value ?? '');
    const safe = typeof value === 'string' && /^[\s\p{C}]*[=+@-]/u.test(text) ? "'" + text : text;
    return '"' + safe.replaceAll('"', '""') + '"';
  };
  return new Blob([rows.map((r) => r.map(escapeCell).join(',')).join('\r\n')], {
    type: 'text/csv;charset=utf-8',
  });
}

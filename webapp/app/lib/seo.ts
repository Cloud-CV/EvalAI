const entities: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  '#39': "'",
  nbsp: ' ',
};
/** Plain text for a search result or link preview, cut between words. */
export function summary(html: string | null | undefined, limit = 160) {
  const text = (html ?? '')
    .slice(0, 4000)
    .replace(/<[^>]*>/g, ' ')
    .replace(/&(amp|lt|gt|quot|#39|nbsp);/g, (_, name: string) => entities[name])
    .replace(/\s+/g, ' ')
    .trim();
  if (text.length <= limit) return text;
  const start = text.slice(0, limit - 1);
  const space = start.lastIndexOf(' ');
  return start.slice(0, space > limit / 2 ? space : undefined).trimEnd() + '…';
}

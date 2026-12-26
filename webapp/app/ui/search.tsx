import { useEffect, useId, useRef, useState, useSyncExternalStore } from 'react';
import { Search, ArrowRight, X } from 'lucide-react';
import { useNavigate, useLocation, Link } from 'react-router';
import { catalogPath, challengePath, useList, useSession } from '../lib/api';
import { type ChallengeSummary, domainLabel } from '../lib/model';
import { useIndex } from '../features/saved';
import { findChallenges, period, periods } from '../lib/discovery';
export const catalogEndpoint = 'next/catalog/';
const compact = () => window.matchMedia('(max-width: 750px)');
function watch(resize: () => void) {
  const media = compact();
  media.addEventListener('change', resize);
  return () => media.removeEventListener('change', resize);
}
export function SearchBox({ hero = false }: { hero?: boolean }) {
  const short = useSyncExternalStore(
    watch,
    () => compact().matches,
    () => false,
  );
  const id = useId(),
    input = useRef<HTMLInputElement>(null);
  const { data: user } = useSession();
  const nav = useNavigate();
  const location = useLocation();
  const initial =
    location.pathname === catalogPath ? new URLSearchParams(location.search).get('q') || '' : '';
  const [q, setQ] = useState(initial),
    [active, setActive] = useState(-1),
    [open, setOpen] = useState(false);
  useEffect(() => {
    setQ(initial);
    setOpen(false);
    setActive(-1);
  }, [initial, location.key]);
  useEffect(() => {
    const focus = (event: KeyboardEvent) => {
      if (
        event.key === '/' &&
        !event.metaKey &&
        !event.ctrlKey &&
        !event.altKey &&
        !(event.target as Element)?.closest('input,textarea,select,[contenteditable],dialog') &&
        !document.querySelector('dialog[open]')
      ) {
        event.preventDefault();
        input.current?.focus();
      }
    };
    document.addEventListener('keydown', focus);
    return () => document.removeEventListener('keydown', focus);
  }, []);
  const expanded = open && !!q.trim();
  const data = useList<ChallengeSummary>(catalogEndpoint, expanded);
  const index = useIndex();
  const filters = new URLSearchParams(location.pathname === catalogPath ? location.search : '');
  for (const field of ['page', 'period', 'q']) filters.delete(field);
  const resetPath = catalogPath + (filters.size ? '?' + filters : '');
  if (q.trim()) filters.set('q', q.trim());
  const resultsPath = catalogPath + (filters.size ? '?' + filters : '');
  const team = filters.get('team');
  const itemPath = (c: ChallengeSummary) =>
    challengePath(c.id) + (user && team && /^\d+$/.test(team) ? '?team=' + team : '');
  const matches = !q.trim()
    ? []
    : findChallenges(
        (data.data ?? []).map((c) => ({ ...c, ...index.data?.[c.id] })),
        filters,
      ).slice(0, 5);
  function go() {
    const item = expanded && active >= 0 ? matches[active] : null;
    nav(item ? itemPath(item) : resultsPath);
    setOpen(false);
    input.current?.blur();
  }
  return (
    <form
      className={hero ? 'search hero-search' : 'search'}
      role="search"
      onSubmit={(e) => {
        e.preventDefault();
        go();
      }}
      onBlur={(e) => {
        if (!e.currentTarget.contains(e.relatedTarget)) {
          setOpen(false);
          setActive(-1);
        }
      }}
    >
      <Search size={22} aria-hidden />
      <input
        ref={input}
        type="search"
        aria-label="Search all challenges"
        aria-autocomplete="list"
        aria-controls={id}
        aria-expanded={expanded}
        aria-activedescendant={expanded && matches[active] ? id + active : undefined}
        role="combobox"
        maxLength={160}
        placeholder={
          hero
            ? 'Search challenges'
            : short
              ? 'Search all challenges'
              : 'Search ongoing, upcoming and past challenges'
        }
        autoComplete="off"
        value={q}
        onChange={(e) => {
          setQ(e.target.value);
          setActive(-1);
          setOpen(true);
        }}
        onFocus={() => setOpen(true)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') {
            setOpen(false);
            setActive(-1);
          }
          if (['ArrowDown', 'ArrowUp'].includes(e.key) && matches.length) {
            e.preventDefault();
            setOpen(true);
            setActive(
              e.key === 'ArrowUp'
                ? active <= 0
                  ? matches.length - 1
                  : active - 1
                : (active + 1) % matches.length,
            );
          }
        }}
      />
      {q && (
        <button
          className="icon"
          type="button"
          aria-label="Clear search"
          onClick={() => {
            setQ('');
            setActive(-1);
            input.current?.focus();
            if (location.pathname === catalogPath) nav(resetPath);
          }}
        >
          <X size={17} />
        </button>
      )}
      {hero ? (
        <button aria-label="Show search results" className="icon primary">
          <ArrowRight size={20} />
        </button>
      ) : (
        <kbd>/</kbd>
      )}
      <div className="matches" hidden={!expanded}>
        {!expanded
          ? null
          : data.isError
            ? 'Search unavailable'
            : data.isPending
              ? 'Searching…'
              : !matches.length
                ? 'No matching challenges'
                : null}
        <div id={id} role="listbox" aria-label="Matching challenges">
          {matches.map((c, i) => (
            <div role="option" key={c.id} id={id + i} aria-selected={active === i}>
              <Link to={itemPath(c)}>
                <b>{c.title}</b>
                <small>
                  {domainLabel(c)} · {periods[period(c)]}
                </small>
              </Link>
            </div>
          ))}
        </div>
        <Link to={resultsPath}>
          Search all periods <ArrowRight size={15} />
        </Link>
      </div>
    </form>
  );
}

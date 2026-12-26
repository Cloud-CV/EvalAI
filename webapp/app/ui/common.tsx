import { useRef, useEffect, useId, useState, useSyncExternalStore, type ReactNode } from 'react';
import { Link, useLocation } from 'react-router';
import { X, ArrowUpRight, LoaderCircle, TriangleAlert } from 'lucide-react';
import { ApiError, httpLink, errorText } from '../lib/api';

export function Brand({ word = false }: { word?: boolean }) {
  return (
    <Link to="/" aria-label="EvalAI home" className={word ? 'word brand' : 'brand'}>
      <img alt="EvalAI" src={word ? '/wordmark.png' : '/mark.png'} />
    </Link>
  );
}
export function Away({
  href,
  children,
  className,
}: {
  href: string;
  children: ReactNode;
  className?: string;
}) {
  const safe = httpLink(href);
  return safe ? (
    <a className={className} href={safe} rel="noopener noreferrer" target="_blank">
      {children}
      <ArrowUpRight size={15} aria-hidden />
    </a>
  ) : (
    <span>{children}</span>
  );
}
export function Dialog({
  title,
  children,
  onClose,
  wide = false,
}: {
  title: string;
  children: ReactNode;
  onClose: () => void;
  wide?: boolean;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const id = useId();
  useEffect(() => {
    const el = ref.current!;
    el.showModal();
    return () => el.close();
  }, []);
  return (
    <dialog
      className={wide ? 'wide' : ''}
      aria-labelledby={id}
      ref={ref}
      onCancel={(e) => {
        e.preventDefault();
        onClose();
      }}
    >
      <div className="between">
        <h2 id={id}>{title}</h2>
        <button type="button" aria-label="Close dialog" className="icon" onClick={onClose}>
          <X size={20} />
        </button>
      </div>
      {children}
    </dialog>
  );
}
export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <div className="loading" role="status">
      <LoaderCircle className="spin" size={21} />
      {label}
    </div>
  );
}
export function Failure({ error, retry }: { error: unknown; retry?: () => void }) {
  const loc = useLocation();
  const denied =
    error instanceof ApiError &&
    error.status === 403 &&
    loc.pathname.startsWith('/web/') &&
    loc.pathname !== '/web/permission-denied';
  return (
    <div role="alert" className="failure">
      <TriangleAlert size={18} />
      <span>{errorText(error)}</span>
      {denied && (
        <Link
          to={'/web/permission-denied?next=' + encodeURIComponent(loc.pathname + loc.search)}
          className="underline"
        >
          Check access
        </Link>
      )}
      {retry && (
        <button type="button" className="btn small" onClick={retry}>
          Retry
        </button>
      )}
    </div>
  );
}
const key = 'evalai.cookies.v1';
export function cookieChoice() {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
function subscribeChoice(onChange: () => void) {
  window.addEventListener('evalai-consent', onChange);
  window.addEventListener('storage', onChange);
  return () => {
    window.removeEventListener('evalai-consent', onChange);
    window.removeEventListener('storage', onChange);
  };
}
export function useCookieChoice() {
  return useSyncExternalStore(subscribeChoice, cookieChoice, () => null);
}
export function CookiePreferences({
  edit = false,
  onDone,
}: {
  edit?: boolean;
  onDone?: () => void;
}) {
  const [open, setOpen] = useState(() => edit || !cookieChoice());
  function choose(choice: string) {
    try {
      localStorage.setItem(key, choice);
      window.dispatchEvent(new Event('evalai-consent'));
    } catch {
      /* Stay optional if browser storage is disabled. */
    }
    setOpen(false);
    onDone?.();
  }
  return open ? (
    <Dialog
      title="Cookie preferences"
      onClose={() => {
        setOpen(false);
        onDone?.();
      }}
    >
      <p>
        Essential cookies keep you signed in. You can accept or decline optional cookies and change
        your choice in Privacy.
      </p>
      {cookieChoice() && <p>Current choice · {cookieChoice()}</p>}
      <div className="actions">
        <button className="btn primary" onClick={() => choose('Accepted')}>
          Accept
        </button>
        <button className="btn" onClick={() => choose('Declined')}>
          Decline
        </button>
      </div>
    </Dialog>
  ) : null;
}
export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <section className="empty">
      <h2>{title}</h2>
      {children}
    </section>
  );
}

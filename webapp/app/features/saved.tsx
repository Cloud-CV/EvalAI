import { useMutation } from '@tanstack/react-query';
import { Star } from 'lucide-react';
import { cache, request, useResource, useSession } from '../lib/api';
import type { ChallengeSummary } from '../lib/model';
type Counts = {
  team_count: number;
  submission_count: number;
  phase_count: number;
  joined: boolean;
  starred: boolean;
};
export type Index = Record<number, Counts>;
const path = 'next/index/';
export function useIndex() {
  return useResource<Index>(path);
}

export function SaveStar({ challenge: c }: { challenge: ChallengeSummary }) {
  const index = useIndex(),
    user = useSession();
  const saved = index.data?.[c.id]?.starred;
  const toggle = useMutation({
    mutationFn: () => request<{ is_starred: boolean }>('challenges/' + c.id + '/', 'POST', {}),
    onSuccess: async (result) => {
      cache.setQueryData<Index>(
        [path],
        (old) => old && { ...old, [c.id]: { ...old[c.id], starred: result.is_starred } },
      );
      await cache.invalidateQueries({ queryKey: [path] });
    },
  });
  if (!user.data || saved === undefined) return null;
  const label = (saved ? 'Unstar ' : 'Star ') + c.title;
  return (
    <div className="save-star">
      <button
        className={'icon frame ' + (saved ? 'chosen' : '')}
        title={label}
        aria-label={label}
        aria-pressed={saved}
        onClick={() => toggle.mutate()}
        disabled={toggle.isPending}
      >
        <Star size={18} fill={saved ? 'currentColor' : 'none'} />
      </button>
      {toggle.error && (
        <span className="tag" role="alert">
          Couldn’t update. Retry.
        </span>
      )}
    </div>
  );
}

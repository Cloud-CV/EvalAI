import type { ReactNode } from 'react';
import { type DehydratedState, HydrationBoundary } from '@tanstack/react-query';
import { useLoaderData } from 'react-router';

/** Start from the data in the server's page, if it sent any. The browser then keeps it current. */
export function Served({ children }: { children: ReactNode }) {
  const served = useLoaderData<{ state?: DehydratedState } | null>();
  return <HydrationBoundary state={served?.state}>{children}</HydrationBoundary>;
}

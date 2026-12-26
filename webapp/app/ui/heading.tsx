import type { ReactNode } from 'react';
import { useRouteLoaderData } from 'react-router';
import type { loader } from '../root';

type HeadingProps = { children: string } | { children: ReactNode; title: string };

/** React hoists metadata when route data is ready, including on direct visits. */
export function Heading(props: HeadingProps) {
  const title = 'title' in props ? props.title : props.children;
  return (
    <>
      <title>{title + ' · EvalAI'}</title>
      <h1>{props.children}</h1>
    </>
  );
}

/**
 * Describe a public page to search engines and link previews. Give its one preferred path.
 * Chat apps show only the middle square of the image.
 */
export function PageMeta({
  title,
  description,
  path,
  image = '/link-preview.jpg',
}: {
  title: string;
  description: string;
  path: string;
  image?: string;
}) {
  const origin = useRouteLoaderData<typeof loader>('root')?.origin;
  if (!origin) return null;
  return (
    <>
      <link rel="canonical" href={origin + path} />
      <meta name="description" content={description} />
      <meta property="og:type" content="website" />
      <meta property="og:site_name" content="EvalAI" />
      <meta property="og:title" content={title} />
      <meta property="og:description" content={description} />
      <meta property="og:url" content={origin + path} />
      <meta property="og:image" content={origin + image} />
      <meta name="twitter:card" content="summary_large_image" />
    </>
  );
}

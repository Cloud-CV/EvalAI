import { type LoaderFunctionArgs, Navigate, redirect, useLocation } from 'react-router';
import { catalogPath } from '../lib/api';
const destination = (path: string) =>
  path.startsWith('/web/host-challenge') ? '/web/challenge-host-teams' : catalogPath;
export function loader({ request }: LoaderFunctionArgs) {
  const { pathname, search } = new URL(request.url);
  return redirect(destination(pathname) + search, 301);
}
export const clientLoader = () => null;
export default function Redirect() {
  const { pathname, search, hash } = useLocation();
  return <Navigate replace to={destination(pathname) + search + hash} />;
}

import { Heading } from '../ui/heading';
import { data, Link } from 'react-router';
import { catalogPath } from '../lib/api';
export const handle = { public: true };
export const loader = () => data(null, { status: 404 });
export const clientLoader = () => null;
export default function Missing() {
  return (
    <main id="page" className="empty">
      <Heading>Page not found</Heading>
      <Link className="btn" to={catalogPath}>
        Browse challenges
      </Link>
    </main>
  );
}

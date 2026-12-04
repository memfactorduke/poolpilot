import { Redirect } from 'expo-router';

import { useHub } from '@/lib/hub';

/** A link to a screen that no longer exists lands on the pool instead of an error page. */
export default function NotFound() {
  const { hub } = useHub();
  return <Redirect href={hub ? '/pool' : '/connect'} />;
}

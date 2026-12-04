import { Redirect } from 'expo-router';

import { useHub } from '@/lib/hub';

/** The app opens on the pool once a hub is set up, and on Connect until then. */
export default function Start() {
  const { hub } = useHub();
  return <Redirect href={hub ? '/pool' : '/connect'} />;
}

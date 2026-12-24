import { useEffect, useState } from 'react';
import { type SwitchCloudAvailability, switchCloudStore } from './switch-cloud-store';

/**
 * Whether this build can connect to Switch Cloud, as {@link switchCloudStore}
 * read it: the same single read that marks the Cloud's server, so a
 * configuration that failed shows as `failed` here rather than as a Cloud
 * that is merely not open yet.
 */
export function useSwitchCloud(): SwitchCloudAvailability {
  const [cloud, setCloud] = useState<SwitchCloudAvailability>(switchCloudStore.availability);
  useEffect(() => {
    let current = true;
    void switchCloudStore.load().then((availability) => {
      if (current) setCloud(availability);
    });
    return () => {
      current = false;
    };
  }, []);
  return cloud;
}

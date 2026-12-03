import { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "react-router";
import { type InstallReturn, readInstallReturn, withoutInstallReturn } from "../../data/installReturn";

/**
 * The outcome an install came back to this page with, taken off the address
 * as soon as it is read so a reload or a shared link does not show it again.
 * The second value forgets it once it has been shown.
 */
export function useInstallReturn(): [InstallReturn | null, () => void] {
  const [params, setParams] = useSearchParams();
  const [outcome, setOutcome] = useState<InstallReturn | null>(() => readInstallReturn(params));

  useEffect(() => {
    if (readInstallReturn(params) === null) return;
    setOutcome(readInstallReturn(params));
    setParams(withoutInstallReturn(params), { replace: true });
  }, [params, setParams]);

  const forget = useCallback(() => setOutcome(null), []);
  return [outcome, forget];
}

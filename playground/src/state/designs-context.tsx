import { createContext, type ReactNode, useContext, useEffect, useState, useSyncExternalStore } from "react";
import { DesignsStore, type Snapshot } from "./designs-store";

const DesignsContext = createContext<DesignsStore | null>(null);

/** Starts the live streams for the signed-in workspace, and stops them on the way out. */
export function DesignsProvider({ children }: { children: ReactNode }) {
  const [store] = useState(() => new DesignsStore());
  useEffect(() => {
    store.start();
    return () => store.stop();
  }, [store]);
  return <DesignsContext.Provider value={store}>{children}</DesignsContext.Provider>;
}

export function useDesignsStore(): DesignsStore {
  const store = useContext(DesignsContext);
  if (store === null) throw new Error("useDesignsStore is used outside DesignsProvider.");
  return store;
}

export function useDesigns(): Snapshot {
  const store = useDesignsStore();
  return useSyncExternalStore(store.subscribe, store.getSnapshot);
}

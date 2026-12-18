import type { SessionState } from "@switch-console/switch-client/contracts/session";
import { createContext, type ReactNode, useCallback, useContext, useState } from "react";
import type { Workspace } from "./workspace";

type Toast = { id: number; text: string };

type PlaygroundContext = {
  workspace: Workspace;
  session: SessionState;
  toast: (text: string) => void;
  theme: "light" | "dark";
  toggleTheme: () => void;
  signOut: () => void;
};

const Context = createContext<PlaygroundContext | null>(null);

export function PlaygroundProvider({
  value,
  children,
}: {
  value: Omit<PlaygroundContext, "toast">;
  children: ReactNode;
}) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const toast = useCallback((text: string) => {
    const id = Date.now() + Math.random();
    setToasts((held) => [...held, { id, text }]);
    setTimeout(() => setToasts((held) => held.filter((each) => each.id !== id)), 6000);
  }, []);
  return (
    <Context.Provider value={{ ...value, toast }}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {toasts.map((each) => (
          <div key={each.id} className="toast">
            {each.text}
          </div>
        ))}
      </div>
    </Context.Provider>
  );
}

export function usePlayground(): PlaygroundContext {
  const value = useContext(Context);
  if (value === null) throw new Error("usePlayground is used outside PlaygroundProvider.");
  return value;
}

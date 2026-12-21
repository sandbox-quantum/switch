import { useEffect, useRef, useState } from "react";
import type { TemplateValidation } from "@switch-console/switch-client/contracts/templates";
import { templateLibrary } from "../../data/clients";

/**
 * Check a document as it is edited, debounced.
 *
 * Advisory throughout: the server accepts an upload whatever comes back, and a
 * check that cannot be reached must never be the reason a form refuses to
 * submit — so a failed request clears the findings rather than inventing one.
 */
export function useTemplateValidation(
  content: string,
  { enabled = true }: { enabled?: boolean } = {},
): { result: TemplateValidation | null; checking: boolean } {
  const [result, setResult] = useState<TemplateValidation | null>(null);
  const [checking, setChecking] = useState(false);
  // Only the newest request may write the result; a slow earlier one landing
  // late would otherwise describe a document that is no longer on screen.
  const latest = useRef(0);

  useEffect(() => {
    // Bumped on every change, including a clear: a request still in flight
    // for the document that was on screen a moment ago must not land.
    const token = ++latest.current;
    if (!enabled || content.trim().length === 0) {
      setResult(null);
      setChecking(false);
      return;
    }

    // A verdict belongs to the document it was given for. Once that document
    // changes, holding it would keep Save disabled by findings nobody can see.
    setResult(null);
    setChecking(true);
    const timer = setTimeout(() => {
      templateLibrary.validate(content)
        .then((r) => {
          if (token === latest.current) setResult(r);
        })
        .catch(() => {
          if (token === latest.current) setResult(null);
        })
        .finally(() => {
          if (token === latest.current) setChecking(false);
        });
    }, 400);

    return () => clearTimeout(timer);
  }, [content, enabled]);

  return { result, checking };
}

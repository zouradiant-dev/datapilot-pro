"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { get } from "./api";
import { errorText } from "./format";

export function useApi<T>(path: string | null, revision = 0) {
  const [version, setVersion] = useState(0);
  const [result, setResult] = useState<{ path: string; revision: number; version: number; data?: T; error?: string }>();
  const refresh = useCallback(() => setVersion((value) => value + 1), []);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    get<T>(path, controller.signal).then(
      (data) => { if (!controller.signal.aborted) setResult({ path, revision, version, data }); },
      (error) => { if (!controller.signal.aborted) setResult({ path, revision, version, error: errorText(error) }); },
    );
    return () => controller.abort();
  }, [path, revision, version]);
  const current = result?.path === path ? result : undefined;
  return {
    data: current?.data, error: current?.error,
    pending: !!path && (current?.revision !== revision || current?.version !== version), refresh,
  };
}

export function useAction() {
  const executing = useRef(false);
  const [busy, setBusy] = useState(false);
  async function run(action: () => Promise<void>) {
    if (executing.current) return;
    executing.current = true;
    setBusy(true);
    try { await action(); } catch (error) { toast.error(errorText(error)); }
    finally { executing.current = false; setBusy(false); }
  }
  return { busy, run };
}

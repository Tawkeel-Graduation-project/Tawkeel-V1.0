"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { chatUsesBackend } from "./api";
import { fetchCredits, type Credits } from "./credits";

/**
 * The balance the chat shows (SCRUM-543), or null when there is nothing to
 * show: unlimited, practice mode, not read yet, or a guest who hasn't asked.
 * `accountToken` is null for guests, who have no balance endpoint.
 */
export function useCredits(accountToken: string | null) {
  const [credits, setCredits] = useState<Credits | null>(null);
  /** Counts the balances the chat brought, so a slower read never replaces a newer one. */
  const updates = useRef(0);
  const exhausted = credits !== null && credits.balance <= 0;

  /** Read an account's balance again. Failing leaves the counter as it is. */
  const refresh = useCallback(
    (signal?: AbortSignal) => {
      if (!chatUsesBackend || !accountToken) return;
      const before = updates.current;
      fetchCredits(accountToken, signal)
        .then((loaded) => {
          const newer = updates.current !== before;
          setCredits((now) => (newer && now && loaded ? { ...loaded, balance: now.balance } : loaded));
        })
        .catch(() => {});
    },
    [accountToken],
  );

  useEffect(() => {
    const controller = new AbortController();
    refresh(controller.signal);
    return () => controller.abort();
  }, [refresh]);

  // Look again whenever the client comes back to the tab: they may have asked
  // in another one, the month may have renewed, or a question was given back.
  useEffect(() => {
    const controller = new AbortController();
    const onVisible = () => {
      if (document.visibilityState === "visible") refresh(controller.signal);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      controller.abort();
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [refresh]);

  /** From the chat: null means unlimited, undefined means not told. */
  const setBalance = useCallback((balance: number | null | undefined) => {
    if (balance === undefined) return;
    updates.current += 1;
    setCredits((now) => (balance === null ? null : { balance, resetsAt: now?.resetsAt ?? null }));
  }, []);

  /** The server refused a question: none left. */
  const setExhausted = useCallback((resetsAt: string | null) => {
    updates.current += 1;
    setCredits({ balance: 0, resetsAt });
  }, []);

  /**
   * At zero: let the user send again, and the server decides. A question can
   * be given back after the screen's count reached zero, or after a 402.
   */
  const recheck = useCallback(() => {
    setCredits(null);
    refresh();
  }, [refresh]);

  return { credits, exhausted, setBalance, setExhausted, refresh, recheck };
}

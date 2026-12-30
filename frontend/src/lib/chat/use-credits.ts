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
  /** The server refused a question (402), rather than the count reaching zero. */
  const [refused, setRefused] = useState(false);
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
          if (!newer) setRefused(false);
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

  // Out of questions: look again when the client comes back to the tab, since
  // the month may have renewed or an admin may have added some.
  useEffect(() => {
    if (!exhausted) return;
    const controller = new AbortController();
    const onVisible = () => {
      if (document.visibilityState === "visible") refresh(controller.signal);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      controller.abort();
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [exhausted, refresh]);

  /** From the chat: null means unlimited, undefined means not told. */
  const setBalance = useCallback((balance: number | null | undefined) => {
    if (balance === undefined) return;
    updates.current += 1;
    setRefused(false);
    setCredits((now) => (balance === null ? null : { balance, resetsAt: now?.resetsAt ?? null }));
  }, []);

  /** The server refused a question: none left. */
  const setExhausted = useCallback((resetsAt: string | null) => {
    updates.current += 1;
    setRefused(true);
    setCredits({ balance: 0, resetsAt });
  }, []);

  /**
   * After a refusal: let the user send again, and the server decides. A
   * stopped question is given back a moment later, so a 402 can be out of date.
   */
  const recheck = useCallback(() => {
    setRefused(false);
    setCredits(null);
    refresh();
  }, [refresh]);

  return { credits, exhausted, refused, setBalance, setExhausted, refresh, recheck };
}

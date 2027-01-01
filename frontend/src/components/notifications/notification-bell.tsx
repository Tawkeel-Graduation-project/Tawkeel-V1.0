"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { Bell, CheckCheck } from "lucide-react";
import { Alert, Button, EmptyState, ErrorState, Skeleton } from "@/components/ui";
import { useAuth } from "@/lib/auth/auth-context";
import type { Role } from "@/lib/auth/types";
import { cn } from "@/lib/cn";
import { formatDateTime, formatNumber } from "@/lib/format";
import {
  badgeText,
  getUnreadCount,
  listNotifications,
  markAllNotificationsRead,
  markNotificationRead,
  notificationsErrorCopy,
  type AppNotification,
} from "@/lib/notifications/api";
import { announceOpenedHere } from "@/lib/notifications/opened";
import { startUnreadPolling, type UnreadPolling } from "@/lib/notifications/polling";

/**
 * SCRUM-572 (PRD S3): the bell in the top bar, with the unread count and the
 * list. The count is polled; the list loads each time the bell is opened.
 */
export function NotificationBell({ role }: { role: Role }) {
  const { token } = useAuth();
  const [unread, setUnread] = useState(0);
  const [open, setOpen] = useState(false);
  const polling = useRef<UnreadPolling | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();

  // Close on every route change (also the browser's back button).
  const pathname = usePathname();
  const [lastPath, setLastPath] = useState(pathname);
  if (pathname !== lastPath) {
    setLastPath(pathname);
    setOpen(false);
  }

  useEffect(() => {
    const poll = startUnreadPolling({
      fetchCount: () => getUnreadCount(token, role),
      onCount: setUnread,
      isVisible: () => document.visibilityState === "visible",
    });
    polling.current = poll;
    document.addEventListener("visibilitychange", poll.wake);
    return () => {
      poll.stop();
      document.removeEventListener("visibilitychange", poll.wake);
    };
  }, [token, role]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      setOpen(false);
      buttonRef.current?.focus();
    };
    const onPointer = (e: PointerEvent) => {
      if (!rootRef.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onPointer);
    };
  }, [open]);

  /** Mark one read without waiting: if it fails, the next poll restores the count. */
  function openNotification(notification: AppNotification) {
    setOpen(false);
    if (notification.link === pathname) announceOpenedHere();
    if (notification.isRead) return;
    setUnread((n) => Math.max(0, n - 1));
    polling.current?.whileMarking(markNotificationRead(token, role, notification.id)).catch(() => {});
  }

  const markAll = useCallback(async () => {
    const work = markAllNotificationsRead(token, role);
    await (polling.current?.whileMarking(work) ?? work);
    setUnread(0);
  }, [token, role]);

  const summary = unread > 0 ? `عدد الإشعارات غير المقروءة: ${formatNumber(unread)}` : "";

  return (
    // On phones the panel is placed against the whole top bar, not the bell.
    <div
      ref={rootRef}
      className="sm:relative"
      onBlur={(e) => {
        // Tabbing out closes it. A null target is a click or a button that got disabled.
        if (e.relatedTarget && !e.currentTarget.contains(e.relatedTarget)) setOpen(false);
      }}
    >
      <button
        ref={buttonRef}
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        aria-label={summary ? `الإشعارات. ${summary}` : "الإشعارات"}
        className="relative grid size-10 place-items-center rounded-lg text-muted hover:bg-surface-muted hover:text-foreground"
      >
        <Bell aria-hidden className="size-5" />
        {unread > 0 ? (
          <span
            aria-hidden
            dir="ltr"
            className="absolute end-0 top-0 min-w-5 rounded-full bg-danger px-1 text-center text-xs/5 font-semibold text-white dark:text-black"
          >
            {badgeText(unread)}
          </span>
        ) : null}
      </button>
      {/* Announces a new count to screen readers. */}
      <span role="status" className="sr-only">
        {summary}
      </span>
      {open ? (
        <NotificationPanel id={panelId} role={role} unread={unread} onOpenItem={openNotification} onMarkAll={markAll} />
      ) : null}
    </div>
  );
}

type ListState =
  | { status: "loading" }
  | { status: "error"; error: unknown }
  | { status: "success"; items: AppNotification[]; nextBefore: string | null };

/** Mounted only while open, so opening it always loads a fresh list. */
function NotificationPanel({
  id,
  role,
  unread,
  onOpenItem,
  onMarkAll,
}: {
  id: string;
  role: Role;
  unread: number;
  onOpenItem: (notification: AppNotification) => void;
  onMarkAll: () => Promise<void>;
}) {
  const { token } = useAuth();
  const [state, setState] = useState<ListState>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState<"more" | "all" | null>(null);
  const [actionError, setActionError] = useState<{ action: "more" | "all"; text: string } | null>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    panelRef.current?.focus();
  }, []);

  useEffect(() => {
    let current = true;
    listNotifications(token, role).then(
      (page) => current && setState({ status: "success", ...page }),
      (error: unknown) => current && setState({ status: "error", error }),
    );
    return () => {
      current = false;
    };
  }, [token, role, attempt]);

  // Something new arrived while the list is open: add it at the top.
  const lastUnread = useRef(unread);
  useEffect(() => {
    const arrived = unread > lastUnread.current;
    lastUnread.current = unread;
    if (!arrived) return;
    let current = true;
    listNotifications(token, role).then(
      (page) =>
        current &&
        setState((s) => {
          if (s.status !== "success") return s;
          const shown = new Set(s.items.map((n) => n.id));
          return { ...s, items: [...page.items.filter((n) => !shown.has(n.id)), ...s.items] };
        }),
      () => {}, // the list already shown stays; opening it again retries
    );
    return () => {
      current = false;
    };
  }, [unread, token, role]);

  async function run(action: "more" | "all", work: () => Promise<void>) {
    setBusy(action);
    setActionError(null);
    // The button is about to be disabled or removed: keep the focus in the panel.
    panelRef.current?.focus();
    try {
      await work();
    } catch (err) {
      setActionError({ action, text: notificationsErrorCopy(err).description });
    } finally {
      setBusy(null);
    }
  }

  const loadMore = (before: string) =>
    run("more", async () => {
      const page = await listNotifications(token, role, before);
      setState((s) =>
        s.status === "success"
          ? { status: "success", items: [...s.items, ...page.items], nextBefore: page.nextBefore }
          : s,
      );
    });

  const markAll = () =>
    run("all", async () => {
      await onMarkAll();
      setState((s) =>
        s.status === "success" ? { ...s, items: s.items.map((n) => ({ ...n, isRead: true })) } : s,
      );
    });

  const items = state.status === "success" ? state.items : [];
  const nextBefore = state.status === "success" ? state.nextBefore : null;
  const canMarkAll = items.length > 0 && (unread > 0 || items.some((n) => !n.isRead));

  return (
    <div
      ref={panelRef}
      id={id}
      role="dialog"
      aria-labelledby={`${id}-title`}
      tabIndex={-1}
      className="absolute inset-x-3 top-full mt-1 flex max-h-[min(70vh,32rem)] flex-col overflow-hidden rounded-xl border border-border bg-surface shadow-lg outline-none! sm:inset-x-auto sm:end-0 sm:w-96"
    >
      <div className="flex min-h-12 items-center justify-between gap-3 border-b border-border px-4 py-2">
        <h2 id={`${id}-title`} className="font-semibold">
          الإشعارات
        </h2>
        {canMarkAll ? (
          <Button
            variant="ghost"
            size="sm"
            className="-me-2"
            loading={busy === "all"}
            disabled={busy !== null}
            icon={<CheckCheck aria-hidden className="size-4" />}
            onClick={() => void markAll()}
          >
            تحديد الكل كمقروء
          </Button>
        ) : null}
      </div>

      {actionError?.action === "all" ? (
        <Alert tone="danger" className="m-3 shrink-0">
          {actionError.text}
        </Alert>
      ) : null}

      <div className="scroll-thin flex-1 overflow-y-auto overscroll-contain">
        {state.status === "loading" ? (
          <div role="status" aria-label="جارٍ تحميل الإشعارات…" className="space-y-5 p-4">
            {[0, 1, 2].map((i) => (
              <div key={i} className="space-y-2">
                <Skeleton className="h-4 w-5/6" />
                <Skeleton className="h-3 w-1/3" />
              </div>
            ))}
          </div>
        ) : state.status === "error" ? (
          <ErrorState
            {...notificationsErrorCopy(state.error)}
            error={state.error}
            className="py-8"
            onRetry={() => {
              setState({ status: "loading" });
              setAttempt((n) => n + 1);
            }}
          />
        ) : items.length === 0 ? (
          <EmptyState
            icon={<Bell aria-hidden className="size-6" />}
            title="لا توجد إشعارات"
            description={
              role === "lawyer"
                ? "ستصلك هنا الطلبات الجديدة وتحديثات التحقق من حسابك."
                : "ستصلك هنا تحديثات طلباتك إلى المحامين."
            }
            className="py-8"
          />
        ) : (
          <>
            <ul className="divide-y divide-border">
              {items.map((n) => (
                <li key={n.id}>
                  <Link
                    href={n.link}
                    prefetch={false}
                    onClick={() => onOpenItem(n)}
                    className="flex gap-3 px-4 py-3 text-sm hover:bg-surface-muted -outline-offset-2!"
                  >
                    <span
                      aria-hidden
                      className={cn("mt-2 size-2 shrink-0 rounded-full", n.isRead ? "bg-transparent" : "bg-primary")}
                    />
                    <span className="min-w-0 flex-1">
                      {n.isRead ? null : <span className="sr-only">غير مقروء: </span>}
                      <span className={cn("block break-words", n.isRead ? "text-muted" : "font-medium")}>
                        {n.message}
                      </span>
                      <time dateTime={n.createdAt} className="mt-0.5 block text-xs text-muted">
                        {formatDateTime(n.createdAt)}
                      </time>
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
            {nextBefore ? (
              <div className="border-t border-border p-2 text-center">
                {actionError?.action === "more" ? (
                  <Alert tone="danger" className="m-1 mb-2 text-start">
                    {actionError.text}
                  </Alert>
                ) : null}
                <Button
                  variant="ghost"
                  size="sm"
                  loading={busy === "more"}
                  disabled={busy !== null}
                  onClick={() => void loadMore(nextBefore)}
                >
                  عرض إشعارات أقدم
                </Button>
              </div>
            ) : null}
          </>
        )}
      </div>
    </div>
  );
}

"use client";

/**
 * Pick weekly time ranges, day by day (SCRUM-379). Used for the lawyer's
 * weekly hours and the client's preferred times. Controlled: the parent keeps
 * the slots and decides when to save. Times are Cairo wall-clock times on a
 * 15-minute grid, like the API.
 */

import { Plus, X } from "lucide-react";
import { cn } from "@/lib/cn";
import {
  TIME_OPTIONS,
  WEEKDAYS,
  nextSlot,
  timeLabel,
  type WeeklySlot,
} from "@/lib/availability/slots";

interface Props {
  value: WeeklySlot[];
  onChange: (slots: WeeklySlot[]) => void;
  /** Problems per weekday, from `slotErrors`. */
  errors?: Record<number, string>;
  disabled?: boolean;
  /** Text for a day without ranges, e.g. "غير متاح". */
  emptyLabel: string;
}

const selectClass =
  "h-9 rounded-lg border border-border bg-surface px-2 text-sm text-foreground " +
  "focus:outline-none focus:ring-2 focus:ring-ring/40 disabled:opacity-60";

export function WeeklySlotsEditor({ value, onChange, errors = {}, disabled = false, emptyLabel }: Props) {
  // Keep each slot's index in `value` so edits change the right one.
  const indexed = value.map((slot, index) => ({ slot, index }));

  const update = (index: number, patch: Partial<WeeklySlot>) =>
    onChange(value.map((s, i) => (i === index ? { ...s, ...patch } : s)));
  const remove = (index: number) => onChange(value.filter((_, i) => i !== index));
  const add = (weekday: number) => {
    const slot = nextSlot(value, weekday);
    if (slot) onChange([...value, slot]);
  };

  return (
    <ul className="divide-y divide-border">
      {WEEKDAYS.map(({ weekday, label }) => {
        // Kept in the order they were added, so a row doesn't jump (and lose
        // focus) while its start time is changed; saving sorts them.
        const day = indexed.filter(({ slot }) => slot.weekday === weekday);
        const error = errors[weekday];
        const canAdd = nextSlot(value, weekday) !== null;
        return (
          <li key={weekday} className="flex flex-col gap-2 py-3 sm:flex-row sm:items-start sm:gap-4">
            <p className="w-20 shrink-0 pt-1.5 text-sm font-medium">{label}</p>
            <div className="min-w-0 flex-1 space-y-2">
              {day.length === 0 ? <p className="pt-1.5 text-sm text-muted">{emptyLabel}</p> : null}
              {day.map(({ slot, index }) => (
                <div key={index} className="flex flex-wrap items-center gap-2">
                  <label className="sr-only" htmlFor={`slot-${index}-start`}>
                    {`${label}: من`}
                  </label>
                  <select
                    id={`slot-${index}-start`}
                    className={cn(selectClass, error && "border-danger")}
                    value={slot.start}
                    disabled={disabled}
                    onChange={(e) => update(index, { start: e.target.value })}
                  >
                    {TIME_OPTIONS.map((t) => (
                      <option key={t} value={t}>
                        {timeLabel(t)}
                      </option>
                    ))}
                  </select>
                  <span className="text-sm text-muted" aria-hidden>
                    إلى
                  </span>
                  <label className="sr-only" htmlFor={`slot-${index}-end`}>
                    {`${label}: إلى`}
                  </label>
                  <select
                    id={`slot-${index}-end`}
                    className={cn(selectClass, error && "border-danger")}
                    value={slot.end}
                    disabled={disabled}
                    onChange={(e) => update(index, { end: e.target.value })}
                  >
                    {TIME_OPTIONS.map((t) => (
                      <option key={t} value={t}>
                        {timeLabel(t)}
                      </option>
                    ))}
                  </select>
                  <button
                    type="button"
                    onClick={() => remove(index)}
                    disabled={disabled}
                    aria-label={`حذف فترة ${label} من ${timeLabel(slot.start)} إلى ${timeLabel(slot.end)}`}
                    className="inline-flex size-9 items-center justify-center rounded-lg text-muted hover:bg-surface-muted hover:text-danger focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 disabled:opacity-60"
                  >
                    <X aria-hidden className="size-4" />
                  </button>
                </div>
              ))}
              {error ? <p className="text-xs text-danger">{error}</p> : null}
            </div>
            <button
              type="button"
              onClick={() => add(weekday)}
              disabled={disabled || !canAdd}
              className="inline-flex h-9 shrink-0 items-center gap-1.5 self-start rounded-lg px-2 text-sm font-medium text-primary hover:bg-primary-soft focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/40 disabled:opacity-50"
            >
              <Plus aria-hidden className="size-4" />
              {`إضافة فترة`}
              <span className="sr-only">{` يوم ${label}`}</span>
            </button>
          </li>
        );
      })}
    </ul>
  );
}

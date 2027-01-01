/** SCRUM-572: the bell's count is at most 15 seconds old while the tab is visible. */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AppError } from "@/lib/errors";
import { NotificationsError } from "./api";
import { POLL_INTERVAL_MS, startUnreadPolling } from "./polling";

let visible = true;
const onCount = vi.fn<(n: number) => void>();
const fetchCount = vi.fn<() => Promise<number>>();
const start = () => startUnreadPolling({ fetchCount, onCount, isVisible: () => visible });
const pass = (ms: number) => vi.advanceTimersByTimeAsync(ms);

beforeEach(() => {
  vi.useFakeTimers();
  visible = true;
  onCount.mockReset();
  fetchCount.mockReset().mockResolvedValue(2);
});
afterEach(() => vi.useRealTimers());

describe("startUnreadPolling", () => {
  it("asks at once, then every 15 seconds", async () => {
    const poll = start();
    await pass(0);
    expect(onCount).toHaveBeenLastCalledWith(2);
    fetchCount.mockResolvedValue(3);
    await pass(POLL_INTERVAL_MS);
    expect(onCount).toHaveBeenLastCalledWith(3);
    expect(fetchCount).toHaveBeenCalledTimes(2);
    poll.stop();
  });

  it("stops for good after stop(), even with a call in flight", async () => {
    let answer!: (n: number) => void;
    fetchCount.mockReturnValue(new Promise((r) => (answer = r)));
    const poll = start();
    await pass(0);
    poll.stop();
    answer(9);
    await pass(POLL_INTERVAL_MS * 3);
    expect(onCount).not.toHaveBeenCalled();
    expect(fetchCount).toHaveBeenCalledTimes(1);
  });

  it("makes no calls while the tab is hidden, and catches up when it is shown", async () => {
    const poll = start();
    await pass(0);
    visible = false;
    await pass(POLL_INTERVAL_MS * 10);
    expect(fetchCount).toHaveBeenCalledTimes(1);
    visible = true;
    poll.wake();
    await pass(0);
    expect(fetchCount).toHaveBeenCalledTimes(2);
    poll.stop();
  });

  it("switching tabs quickly never goes over the rate limit", async () => {
    const poll = start();
    await pass(0);
    for (let i = 0; i < 50; i++) {
      poll.wake();
      await pass(100);
    }
    expect(fetchCount).toHaveBeenCalledTimes(1);
    poll.stop();
  });

  it("keeps going after a network failure", async () => {
    fetchCount.mockRejectedValueOnce(new AppError("network"));
    const poll = start();
    await pass(0);
    expect(onCount).not.toHaveBeenCalled();
    await pass(POLL_INTERVAL_MS);
    expect(onCount).toHaveBeenCalledWith(2);
    poll.stop();
  });

  it("waits as long as Retry-After says", async () => {
    fetchCount.mockRejectedValueOnce(new NotificationsError("unknown", 429, 40));
    const poll = start();
    await pass(0);
    await pass(39_000);
    expect(fetchCount).toHaveBeenCalledTimes(1);
    await pass(1_000);
    expect(fetchCount).toHaveBeenCalledTimes(2);
    poll.stop();
  });

  it("stops when the session is no longer valid", async () => {
    fetchCount.mockRejectedValue(new AppError("unauthorized"));
    const poll = start();
    await pass(POLL_INTERVAL_MS * 5);
    poll.wake();
    await pass(POLL_INTERVAL_MS);
    expect(fetchCount).toHaveBeenCalledTimes(1);
  });

  it("drops a count that was read before the user marked something", async () => {
    let answer!: (n: number) => void;
    fetchCount.mockReturnValueOnce(new Promise((r) => (answer = r)));
    const poll = start();
    await pass(0);
    await poll.whileMarking(Promise.resolve());
    answer(5);
    await pass(0);
    expect(onCount).not.toHaveBeenCalled();
    await pass(POLL_INTERVAL_MS);
    expect(onCount).toHaveBeenCalledWith(2);
    poll.stop();
  });

  it("drops a count read while a mark is still being saved", async () => {
    const poll = start();
    await pass(0);
    onCount.mockClear();
    let saved!: () => void;
    const marking = poll.whileMarking(new Promise<void>((r) => (saved = r)));
    await pass(POLL_INTERVAL_MS);
    expect(fetchCount).toHaveBeenCalledTimes(2);
    expect(onCount).not.toHaveBeenCalled();
    saved();
    await marking;
    await pass(POLL_INTERVAL_MS);
    expect(onCount).toHaveBeenCalledTimes(1);
    poll.stop();
  });

  it("a failed mark is reported to the caller and counting goes on", async () => {
    const poll = start();
    await pass(0);
    onCount.mockClear();
    await expect(poll.whileMarking(Promise.reject(new AppError("network")))).rejects.toMatchObject({ kind: "network" });
    await pass(POLL_INTERVAL_MS);
    expect(onCount).toHaveBeenCalledTimes(1);
    poll.stop();
  });

  it("is not delayed when the computer's clock is moved back", async () => {
    const poll = start();
    await pass(0);
    vi.setSystemTime(Date.now() - 60 * 60 * 1000);
    poll.wake();
    await pass(POLL_INTERVAL_MS);
    expect(fetchCount).toHaveBeenCalledTimes(2);
    poll.stop();
  });
});

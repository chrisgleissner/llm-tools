import { rmSync } from "node:fs";

const GIVE_UP_MS = 10_000;

/**
 * Removes a test's directory. A process that was just stopped can still write its last file there, which makes the removal fail
 * (ENOTEMPTY, on Windows also EBUSY or EPERM), so it is tried again for up to 10 s. The `maxRetries` option of `rmSync` is not used: its waits differ between platforms.
 */
export function removeTree(dir: string): void {
  const end = Date.now() + GIVE_UP_MS;
  for (;;) {
    try {
      rmSync(dir, { recursive: true, force: true });
      return;
    } catch (error) {
      if (Date.now() >= end) throw error;
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 100); // a synchronous sleep: some callers are not async
    }
  }
}

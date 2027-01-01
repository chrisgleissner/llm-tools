import { rmSync } from "node:fs";

/** Removes a test's directory. A process that was just stopped can still write its last file there, which makes the removal fail with ENOTEMPTY, so it is tried again for up to 11 s. */
export const removeTree = (dir: string): void => rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });

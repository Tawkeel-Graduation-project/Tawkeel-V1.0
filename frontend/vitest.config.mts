import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

/**
 * Unit tests for frontend logic (SCRUM-615): error mapping and API helpers.
 * Node environment: Response, fetch streams and TextDecoder are built in.
 * Component tests (*.test.tsx) ask for happy-dom in their first line.
 */
export default defineConfig({
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  test: {
    environment: "node",
    include: ["src/**/*.test.{ts,tsx}"],
  },
});

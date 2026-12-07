import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

// Component and unit tests (`npm test`). Tests live next to the code as
// *.test.ts / *.test.tsx and run in jsdom; "@/..." resolves to src/ as in tsconfig.
export default defineConfig({
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
    setupFiles: ["./src/test/setup.ts"],
  },
});

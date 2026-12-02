import { defineConfig } from "vitest/config";

const coreContract = "src/mcp-core-contract.test.ts";

export default defineConfig({
  test: {
    pool: "forks",
    poolOptions: { forks: { execArgv: ["--no-node-snapshot"] } },
    // Bound parallel Mastra module loads and large-context fixtures on local hosts.
    maxWorkers: 4,
    projects: [
      {
        extends: true,
        test: {
          name: "agent",
          include: ["src/**/*.test.ts"],
          exclude: ["src/**/*.integration.test.ts", coreContract],
        },
      },
      {
        extends: true,
        test: {
          name: "core-contract",
          include: [coreContract],
          // Wait for the parallel tests before starting the real Python MCP process.
          sequence: { groupOrder: 1 },
        },
      },
    ],
  },
});

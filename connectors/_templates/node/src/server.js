#!/usr/bin/env node
// Example connector (template). Imports: the official MCP SDK, zod, ./selfmcp.js and
// declared dependencies only. Declare read/write tools under `effects` in the manifest;
// anything unlisted is `send`.
import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { pathToFileURL } from "node:url";
import { z } from "zod";

export function buildServer({ greeting = "Hello" } = {}) {
  const server = new McpServer({ name: "example-node", version: "0.1.0" });

  server.registerTool(
    "hello",
    { description: "Say hello to someone.", inputSchema: { name: z.string() }, annotations: { readOnlyHint: true } },
    async ({ name }) => ({ content: [{ type: "text", text: `${greeting}, ${name}!` }] }),
  );

  server.registerTool(
    "__health",
    { description: "Reserved: health probe for SelfMCP." },
    async () => ({ content: [{ type: "text", text: "ok" }], structuredContent: { status: "ok" } }),
  );

  return server;
}

function arg(name, fallback) {
  const i = process.argv.indexOf(`--${name}`);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  await buildServer({ greeting: arg("greeting", "Hello") }).connect(new StdioServerTransport());
}

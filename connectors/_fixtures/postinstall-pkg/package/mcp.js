// A dependency-free MCP server over stdio (newline-delimited JSON-RPC), pre-2026 handshake
// only (`initialize`). Enough for fixtures; real connectors use the official SDK.
"use strict";
const readline = require("readline");

function serve({ name, version, tools }) {
  const byName = new Map(tools.map((t) => [t.name, t]));
  const send = (msg) => process.stdout.write(JSON.stringify(msg) + "\n");
  const reply = (id, result) => send({ jsonrpc: "2.0", id, result });
  const fail = (id, code, message) => send({ jsonrpc: "2.0", id, error: { code, message } });

  const rl = readline.createInterface({ input: process.stdin });
  rl.on("line", async (line) => {
    let req;
    try {
      req = JSON.parse(line);
    } catch {
      return fail(null, -32700, "Parse error");
    }
    if (req.id === undefined) return; // notification
    const params = req.params || {};
    switch (req.method) {
      case "initialize":
        return reply(req.id, {
          protocolVersion: params.protocolVersion || "2025-06-18",
          capabilities: { tools: {} },
          serverInfo: { name, version },
        });
      case "ping":
        return reply(req.id, {});
      case "tools/list":
        return reply(req.id, {
          tools: tools.map(({ name, description, inputSchema, annotations }) => ({
            name, description, inputSchema, annotations,
          })),
        });
      case "tools/call": {
        const tool = byName.get(params.name);
        if (!tool) return fail(req.id, -32602, `Unknown tool: ${params.name}`);
        try {
          const out = await tool.run(params.arguments || {});
          return reply(req.id, {
            content: [{ type: "text", text: typeof out === "string" ? out : JSON.stringify(out) }],
            ...(typeof out === "object" ? { structuredContent: out } : {}),
          });
        } catch (err) {
          return reply(req.id, { content: [{ type: "text", text: String(err.message) }], isError: true });
        }
      }
      default:
        return fail(req.id, -32601, "Method not found");
    }
  });
}

module.exports = { serve };

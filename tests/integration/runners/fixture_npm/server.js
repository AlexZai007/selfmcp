// Stdio MCP server for the npm/verdaccio runner test (no dependencies).
const fs = require("fs");
const path = require("path");
const readline = require("readline");
const send = (m) => process.stdout.write(JSON.stringify(m) + "\n");
readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const msg = JSON.parse(line);
  if (msg.method === "initialize") {
    send({ jsonrpc: "2.0", id: msg.id, result: { protocolVersion: "2025-06-18",
      capabilities: { tools: {} }, serverInfo: { name: "probe-npm", version: "0" } } });
  } else if (msg.method === "tools/call") {
    const a = msg.params.arguments || {};
    const ran = fs.existsSync(path.join(__dirname, "POSTINSTALL_RAN"));
    const text = msg.params.name === "postinstall_ran" ? String(ran) : String(a.text || "");
    send({ jsonrpc: "2.0", id: msg.id, result: { content: [{ type: "text", text }] } });
  } else if (msg.id !== undefined) {
    send({ jsonrpc: "2.0", id: msg.id, error: { code: -32601, message: "no" } });
  }
});

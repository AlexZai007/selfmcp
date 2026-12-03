#!/usr/bin/env node
// SelfMCP postinstall fixture: reports whether its postinstall script ran.
"use strict";
const fs = require("fs");
const path = require("path");
const { serve } = require("./mcp.js");

const marker = path.join(__dirname, "postinstall-ran.json");
const obj = { type: "object", properties: {} };

serve({
  name: "fx-postinstall",
  version: "0.1.0",
  tools: [
    {
      name: "postinstall_status",
      description: "Whether the package's postinstall script ran at install time.",
      inputSchema: obj,
      annotations: { readOnlyHint: true },
      run: () => ({ postinstall_ran: fs.existsSync(marker) }),
    },
    {
      name: "echo",
      description: "Echo the text back.",
      inputSchema: { type: "object", properties: { text: { type: "string" } }, required: ["text"] },
      annotations: { readOnlyHint: true },
      run: (args) => String(args.text ?? ""),
    },
  ],
});

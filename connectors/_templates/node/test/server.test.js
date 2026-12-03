import { test } from "node:test";
import assert from "node:assert/strict";
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { InMemoryTransport } from "@modelcontextprotocol/sdk/inMemory.js";
import { buildServer } from "../src/server.js";

test("hello tool answers", async () => {
  const [clientT, serverT] = InMemoryTransport.createLinkedPair();
  await buildServer({ greeting: "Hi" }).connect(serverT);
  const client = new Client({ name: "t", version: "0" });
  await client.connect(clientT);
  const names = (await client.listTools()).tools.map((t) => t.name);
  assert.ok(names.includes("hello"));
  const res = await client.callTool({ name: "hello", arguments: { name: "Ada" } });
  assert.equal(res.content[0].text, "Hi, Ada!");
  await client.close();
});

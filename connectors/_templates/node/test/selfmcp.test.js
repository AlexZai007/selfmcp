import { test } from "node:test";
import assert from "node:assert/strict";
import { setup, emit } from "../src/selfmcp.js";

test("password step is sensitive", () => {
  const r = setup.needInput("password", "Password", { password: setup.passwordField("Password") });
  assert.equal(r.step.sensitive, true);
  assert.deepEqual(r.step.schema.required, ["password"]);
  assert.throws(() => setup.needInput("Bad Id", "x", {}));
});

test("done and error shapes", () => {
  assert.deepEqual(setup.done({ accountLabel: "a" }), { status: "done", secret_outputs: {}, account_label: "a" });
  assert.deepEqual(setup.error("x", { restart: true }), { status: "error", message: "x", restart: true });
});

test("emit refuses reserved and oversized events", async () => {
  await assert.rejects(emit("__x", {}));
  await assert.rejects(emit("t.big", { pad: "x".repeat(17 * 1024) }));
});

// SelfMCP helpers for Node connectors: the same contract as the Python
// `selfmcp_connector_sdk` (ARCH §4.6, §4.9). Standard library only.

const BRIDGE_URL = () => (process.env.SELFMCP_BRIDGE_URL || "http://127.0.0.1:8081").replace(/\/$/, "");
export const EVENT_MAX_BYTES = 16 * 1024;
const STEP_ID = /^[a-z][a-z0-9_]{0,39}$/;

async function post(path, body) {
  const headers = { "Content-Type": "application/json" };
  if (process.env.SELFMCP_BRIDGE_TOKEN) headers.Authorization = `Bearer ${process.env.SELFMCP_BRIDGE_TOKEN}`;
  const res = await fetch(BRIDGE_URL() + path, {
    method: "POST", headers, body: JSON.stringify(body), signal: AbortSignal.timeout(5000),
  });
  if (!res.ok) throw new Error(`bridge answered ${res.status}`);
}

/** Emit a declared event (service connectors only). */
export async function emit(type, data) {
  if (!type || type.startsWith("__")) throw new Error("event type is empty or reserved");
  if (Buffer.byteLength(JSON.stringify(data)) > EVENT_MAX_BYTES) throw new Error("event data larger than 16 KB");
  await post("/emit", { type, data });
}

/** Replace the value of a declared output slot (e.g. a refreshed token). */
export async function secretUpdate(slot, value) {
  if (!slot || slot.startsWith("__")) throw new Error("slot name is empty or reserved");
  await post("/secret_update", { slot, value });
}

/** `__setup` result builders. */
export const setup = {
  textField: (title, extra = {}) => ({ type: "string", title, ...extra }),
  passwordField: (title, extra = {}) => ({ type: "string", title, format: "password", ...extra }),
  needInput(stepId, title, fields, { message = "", required, sensitive = false, retryAfterS = null } = {}) {
    if (!STEP_ID.test(stepId)) throw new Error("step id must match ^[a-z][a-z0-9_]{0,39}$");
    const isSensitive = sensitive || Object.values(fields).some((f) => f.format === "password");
    return {
      status: "need_input",
      step: { id: stepId, title, message, sensitive: isSensitive,
        schema: { type: "object", properties: fields, required: required ?? Object.keys(fields) } },
      retry_after_s: retryAfterS,
    };
  },
  done: ({ accountLabel, secretOutputs = {} } = {}) => ({
    status: "done", secret_outputs: secretOutputs, ...(accountLabel ? { account_label: accountLabel } : {}),
  }),
  error: (message, { restart = false } = {}) => ({ status: "error", message, restart }),
};

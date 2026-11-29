#!/usr/bin/env node
// Run an EZ Coder goal headless in real goal mode (EZ Goals coordinator + workers) over ACP.
// Usage: ez-goal-run.mjs <goalDir> [maxRounds=8]
// The goal dir must contain goal.json with startedAt set (active phase, no start card).
// Done when <goalDir>/DONE.md exists, or maxRounds turns ran. Log: <goalDir>/logs/acp-run.jsonl
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const goalDir = path.resolve(process.argv[2] || "");
const maxRounds = Number(process.argv[3] || 8);
if (!fs.existsSync(path.join(goalDir, "goal.json"))) { console.error("no goal.json in", goalDir); process.exit(2); }
fs.mkdirSync(path.join(goalDir, "logs"), { recursive: true });
const log = fs.createWriteStream(path.join(goalDir, "logs", "acp-run.jsonl"), { flags: "a" });
const note = (o) => log.write(JSON.stringify({ t: new Date().toISOString(), ...o }) + "\n");

const child = spawn("ezcoder", ["acp"], { cwd: goalDir, stdio: ["pipe", "pipe", "pipe"], env: process.env });
child.stderr.on("data", (d) => note({ stderr: d.toString().slice(0, 2000) }));
let nextId = 1; const pending = new Map(); let buf = "";
const send = (msg) => child.stdin.write(JSON.stringify({ jsonrpc: "2.0", ...msg }) + "\n");
const request = (method, params) => new Promise((resolve, reject) => {
  const id = nextId++; pending.set(id, { resolve, reject }); send({ id, method, params });
});
let lastText = "";
child.stdout.on("data", (chunk) => {
  buf += chunk.toString();
  let i;
  while ((i = buf.indexOf("\n")) >= 0) {
    const line = buf.slice(0, i).trim(); buf = buf.slice(i + 1);
    if (!line) continue;
    let msg; try { msg = JSON.parse(line); } catch { note({ raw: line.slice(0, 500) }); continue; }
    if (msg.id !== undefined && !msg.method && pending.has(msg.id)) {
      const p = pending.get(msg.id); pending.delete(msg.id);
      msg.error ? p.reject(new Error(JSON.stringify(msg.error))) : p.resolve(msg.result);
      continue;
    }
    if (msg.method === "session/update") {
      const u = msg.params?.update || {};
      if (u.sessionUpdate === "agent_message_chunk" && u.content?.text) { lastText += u.content.text; continue; }
      if (u.sessionUpdate === "agent_thought_chunk") continue;
      note({ update: u.sessionUpdate, title: u.title, status: u.status, kind: u.kind });
      continue;
    }
    if (msg.method && msg.id !== undefined) {
      // Agent -> client requests: approve tool permissions; refuse anything else.
      if (msg.method === "session/request_permission") {
        const opts = msg.params?.options || [];
        const pick = opts.find((o) => o.kind === "allow_always") || opts.find((o) => o.kind === "allow_once") || opts[0];
        send({ id: msg.id, result: { outcome: pick ? { outcome: "selected", optionId: pick.optionId } : { outcome: "cancelled" } } });
      } else {
        send({ id: msg.id, error: { code: -32601, message: "not supported by headless runner" } });
      }
      note({ agentRequest: msg.method });
      continue;
    }
    note({ notify: msg.method });
  }
});
const done = () => fs.existsSync(path.join(goalDir, "DONE.md"));
(async () => {
  await request("initialize", { protocolVersion: 1, clientCapabilities: { fs: { readTextFile: false, writeTextFile: false }, terminal: false } });
  const s = await request("session/new", { cwd: goalDir, mcpServers: [] });
  note({ session: s.sessionId });
  const flush = (round) => { note({ round, reply: lastText.slice(-4000) }); lastText = ""; };
  let r = await request("session/prompt", { sessionId: s.sessionId, prompt: [{ type: "text", text: "start" }], _meta: { gg: { goalTurn: "kickoff" } } });
  flush(0); note({ stop: r?.stopReason });
  for (let round = 1; round < maxRounds && !done(); round++) {
    r = await request("session/prompt", { sessionId: s.sessionId, prompt: [{ type: "text", text:
      "Keep going on the goal without waiting for me: collect any finished workers, start the next work, and verify. When every independently achievable requirement is verified, write DONE.md in the goal folder (what was built, verification evidence, what is left) and finish." }] });
    flush(round); note({ stop: r?.stopReason });
  }
  note({ finished: true, done: done() });
  console.log(done() ? "GOAL_RUN_DONE" : "GOAL_RUN_STOPPED");
  child.kill("SIGTERM"); process.exit(0);
})().catch((e) => { note({ error: String(e) }); console.log("GOAL_RUN_ERROR " + e); child.kill("SIGTERM"); process.exit(1); });

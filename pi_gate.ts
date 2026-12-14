// The board's check on every tool call of a Pi run (Pi asks nobody before a tool runs). Loaded with `pi -e` from the
// copy the board makes at its start (agents.runtime). Each call goes to pi_gate.py (BOARD_PI_GATE names how to start
// it), which answers {block, reason, terminate?}: the board's policy for shell commands, a question for secret files and the
// board's own rights files, never an edit of the board's live data. A gate that is missing, fails or says nothing
// blocks the call: a Pi run never goes unchecked.
import { spawn } from "node:child_process";

const FAILED =
  "The board's check of this step failed, so the step was not run. That is a fault of the board, not an answer: try " +
  "the step once more, and if it fails again, go on without it and say so in your report.";

type Gate = { argv: string[] };

function ask(gate: Gate, call: object, signal?: AbortSignal): Promise<string> {
  return new Promise((resolve) => {
    let out = "";
    let done = false;
    const end = (s: string) => {
      if (!done) {
        done = true;
        resolve(s);
      }
    };
    const p = spawn(gate.argv[0], gate.argv.slice(1), { stdio: ["pipe", "pipe", "ignore"], windowsHide: true });
    p.stdout.setEncoding("utf8");
    p.stdout.on("data", (d: string) => (out += d));
    p.on("error", () => end(""));
    p.on("close", () => end(out));
    signal?.addEventListener("abort", () => {
      p.kill();
      end("");
    });
    p.stdin.on("error", () => undefined);
    p.stdin.end(JSON.stringify(call));
  });
}

export default function (pi: any) {
  pi.on("tool_call", async (event: any, ctx: any) => {
    let gate: Gate;
    try {
      gate = JSON.parse(process.env.BOARD_PI_GATE || "");
      if (!Array.isArray(gate.argv) || !gate.argv.length) throw new Error("no gate");
    } catch {
      return { block: true, reason: FAILED };
    }
    const out = await ask(gate, { tool: event.toolName, input: event.input, cwd: ctx?.cwd || process.cwd() }, ctx?.signal);
    try {
      const r = JSON.parse(out);
      return r && r.block ? { block: true, reason: String(r.reason || FAILED), ...(r.terminate ? { terminate: true } : {}) } : undefined;
    } catch {
      return { block: true, reason: FAILED };
    }
  });
}

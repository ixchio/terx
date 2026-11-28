// Runs Stagehand's real act() and its local action cache for the TERX
// perturbation benchmark. No model API key is used.
//
//   node adapter.mjs <directory where @browserbasehq/stagehand is installed>
//
// Protocol: one JSON object per line on stdin; one reply per line on stdout,
// prefixed with "@@". Commands: init, act, close.
//
// The model is replaced by an oracle:
// - When recording, the harness names the correct element (its Chrome
//   backendNodeId) and the oracle returns exactly that element. This is the
//   most favorable assumption for Stagehand: a perfect model at record time.
// - When replaying, the oracle is told nothing. If Stagehand calls the model
//   (a cache miss or a self-heal), the call is counted and answered with "no
//   element", so the step ends there. What a real model would have done on
//   that fallback is not measured.
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";
import readline from "node:readline";

const installDir = process.argv[2];
if (!installDir) {
  console.error("usage: node adapter.mjs <stagehand install dir>");
  process.exit(2);
}
const require = createRequire(pathToFileURL(installDir + "/package.json"));
const { Stagehand, LLMClient } = await import(
  pathToFileURL(require.resolve("@browserbasehq/stagehand"))
);
const { version } = require("@browserbasehq/stagehand/package.json");

class OracleClient extends LLMClient {
  constructor() {
    super("oracle/perfect-at-record-time");
    this.type = "oracle";
    this.hasVision = false;
    this.calls = 0;
    this.answer = null; // { backendNodeId, method, arguments, description }
  }

  async createChatCompletion({ options }) {
    this.calls += 1;
    let action = null;
    if (this.answer) {
      // Element ids in Stagehand's prompt are "<frame ordinal>-<backendNodeId>".
      const prompt = JSON.stringify(options.messages);
      const match = prompt.match(new RegExp("\\[(\\d+-" + this.answer.backendNodeId + ")\\]"));
      if (match) {
        action = {
          elementId: match[1],
          description: this.answer.description,
          method: this.answer.method,
          arguments: this.answer.arguments,
        };
      }
    }
    return {
      data: { action, twoStep: false },
      usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
    };
  }
}

const oracle = new OracleClient();
let stagehand = null;

const reply = (payload) => process.stdout.write("@@" + JSON.stringify(payload) + "\n");

async function handle(message) {
  if (message.cmd === "init") {
    stagehand = new Stagehand({
      env: "LOCAL",
      localBrowserLaunchOptions: { cdpUrl: message.cdpUrl },
      llmClient: oracle,
      cacheDir: message.cacheDir,
      domSettleTimeout: message.domSettleTimeout ?? 500,
      verbose: 0,
      disablePino: true,
    });
    await stagehand.init();
    return { ok: true, version };
  }
  if (message.cmd === "act") {
    oracle.calls = 0;
    oracle.answer = message.target
      ? {
          backendNodeId: message.target,
          method: message.method,
          arguments: message.arguments ?? [],
          description: message.instruction,
        }
      : null;
    const page = stagehand.context.pages()[0];
    try {
      const result = await stagehand.act(message.instruction, {
        variables: message.variables ?? undefined,
        page,
        timeout: message.timeout ?? 10000,
      });
      return {
        ok: true,
        success: Boolean(result.success),
        llmCalls: oracle.calls,
        selector: result.actions?.[0]?.selector ?? null,
        message: String(result.message ?? "").slice(0, 300),
      };
    } catch (error) {
      return {
        ok: true,
        success: false,
        llmCalls: oracle.calls,
        selector: null,
        message: String(error?.message ?? error).slice(0, 300),
      };
    }
  }
  if (message.cmd === "close") {
    try {
      await stagehand?.close();
    } catch {
      // The browser is owned by the harness; closing is best effort.
    }
    return { ok: true, closed: true };
  }
  return { ok: false, error: "unknown command: " + message.cmd };
}

const lines = readline.createInterface({ input: process.stdin });
for await (const line of lines) {
  if (!line.trim()) continue;
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    reply({ ok: false, error: "invalid JSON" });
    continue;
  }
  try {
    reply({ id: message.id, ...(await handle(message)) });
  } catch (error) {
    reply({ id: message.id, ok: false, error: String(error?.message ?? error).slice(0, 300) });
  }
  if (message.cmd === "close") break;
}
process.exit(0);

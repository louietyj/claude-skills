// Fetches TEN VAD's prebuilt wasm at a pinned commit, for the relay to bundle.
// Run by wrangler before every dev and deploy build ([build] in wrangler.toml).
// Not committed: its license adds conditions on redistributing it (README, "Pauses").
// Needs Node 18+ (global fetch).
import { createHash } from "node:crypto";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const COMMIT = "d3bf5b1719f89e81c91d42c9bdc6b23fa5cf6a76";
const URL_ = `https://raw.githubusercontent.com/TEN-framework/ten-vad/${COMMIT}/lib/Web/ten_vad.wasm`;
const SHA256 = "1ec0b9640683987e15a4e54e4ce5642b2447c6e5d82b1be889b5099c75434fc3";
const OUT = join(dirname(fileURLToPath(import.meta.url)), "ten_vad.wasm");

const sha = (b) => createHash("sha256").update(b).digest("hex");

if (!existsSync(OUT) || sha(readFileSync(OUT)) !== SHA256) {
  const resp = await fetch(URL_);
  if (!resp.ok) throw new Error(`ten_vad.wasm: HTTP ${resp.status} from ${URL_}`);
  const bytes = Buffer.from(await resp.arrayBuffer());
  if (sha(bytes) !== SHA256) throw new Error(`ten_vad.wasm: sha256 ${sha(bytes)}, expected ${SHA256}`);
  writeFileSync(OUT, bytes);
}

import { build } from "esbuild"
import { mkdir, readFile, writeFile } from "node:fs/promises"
import { fileURLToPath } from "node:url"

const dir = fileURLToPath(new URL(".", import.meta.url))
const out = fileURLToPath(new URL("../build/remote/", import.meta.url))
await mkdir(out, { recursive: true })
await build({
  absWorkingDir: dir, entryPoints: ["bridge.mjs"], platform: "node", format: "esm",
  target: "node22", bundle: true, minify: true, legalComments: "inline",
  outfile: out + "bridge.mjs",
})
const mit = await readFile(dir + "node_modules/effect/LICENSE", "utf8")
await writeFile(out + "THIRD-PARTY.txt", [
  "@opentunnel/client and @opentunnel/protocol\nCopyright (c) 2026 opentunnel",
  "qrcode-generator\nCopyright (c) 2009 Kazuhiko Arase",
  "effect\n" + mit.trim(),
].join("\n\n") + "\n")

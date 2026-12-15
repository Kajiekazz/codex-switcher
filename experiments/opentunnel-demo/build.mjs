import { createHash } from "node:crypto"
import { copyFile, mkdir, readFile, writeFile } from "node:fs/promises"

const arch = process.argv[2] || process.arch
if (process.platform !== "win32" || !["x64", "arm64"].includes(arch) || process.arch !== arch) {
  throw new Error("Build on a Windows runner matching the requested architecture")
}
const name = `Switcher-OpenTunnel-Demo-${arch}.exe`
const outfile = `out/${name}`
await mkdir("out", { recursive: true })
const result = await Bun.build({
  entrypoints: ["./main.mjs"],
  format: "esm",
  minify: true,
  compile: {
    outfile,
    target: `bun-windows-${arch}`,
    autoloadBunfig: false,
    autoloadDotenv: false,
    autoloadTsconfig: false,
    autoloadPackageJson: false,
    execArgv: ["--smol", "--use-system-ca", "--"],
    windows: {},
  },
})
if (!result.success) throw new AggregateError(result.logs, "Compilation failed")

const binary = await readFile(outfile)
const pe = binary.readUInt32LE(0x3c)
if (binary.readUInt32LE(pe) !== 0x4550 || binary.readUInt16LE(pe + 4) !== (arch === "arm64" ? 0xaa64 : 0x8664)) {
  throw new Error("Unexpected Windows executable architecture")
}
const sha = createHash("sha256").update(binary).digest("hex")
await writeFile(`${outfile}.sha256`, `${sha}  ${name}\n`)
await copyFile("README.md", "out/README.md")
const license = await readFile("node_modules/effect/LICENSE", "utf8")
const notices = `
@opentunnel/client and @opentunnel/protocol
Copyright (c) 2026 opentunnel

qrcode-generator
Copyright (c) 2009 Kazuhiko Arase

effect
${license.trim()}

Bun runtime (${Bun.version}) and bundled components
https://github.com/oven-sh/bun/blob/bun-v${Bun.version}/LICENSE.md
`
await writeFile("out/THIRD-PARTY.txt", notices.trim() + "\n")
console.log(`::notice::${name} SHA-256 ${sha}`)

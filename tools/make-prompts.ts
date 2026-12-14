import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

// Builds the compaction cases out of a pi-optchat checkout, so the endpoint is
// benchmarked with the prompts the plugin really sends.
//   PI_OPTCHAT  path to the pi-optchat repo (default: ../../Git-Clones/pi-optchat)
//   OUT_DIR     where the case files go (default: <repo>/prompts)
const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '..')
const repo = process.env.PI_OPTCHAT ?? resolve(root, '..', '..', 'Git-Clones', 'pi-optchat')
const outDir = process.env.OUT_DIR ?? join(root, 'prompts')

const { COMPACT, compaction } = await import(pathToFileURL(join(repo, 'src/core/prompts.ts')).href)
const { NODE } = await import(pathToFileURL(join(repo, 'src/core/memory.ts')).href)

const readme = readFileSync(join(repo, 'README.md'), 'utf8')
const shim = readFileSync(join(here, 'download-gguf.ps1'), 'utf8')

const line = (text: string) => text.replace(/[\r\n]+/g, ' ').slice(0, 400)
const view = (n: number, seed: string) => `<chat>\n${Array.from({ length: n }, (_, i) =>
  `${i}+1|${line(seed.slice((i * 137) % Math.max(1, seed.length - 400), (i * 137) % Math.max(1, seed.length - 400) + 300))}`).join('\n')}\n</chat>`

type Compression = Parameters<typeof compaction>[0]

function build(name: string, source: string, part: Compression['part'], context: string, call?: Compression['call']) {
  const task = context + '\n\n' + compaction({ source, part, context, images: [], call })
  return { name, source_bytes: Buffer.byteLength(source), context_bytes: Buffer.byteLength(context), task_bytes: Buffer.byteLength(task), system: COMPACT, task }
}

const small = shim.slice(0, 1400)
const twoLines = [shim.slice(0, NODE - 1), shim.slice(NODE, 2 * NODE - 1)]
const paste = readme.repeat(3).slice(0, 60_000)
const bigView = view(240, readme)
const toolCall = `tool: pwsh {"command":"${readme.slice(0, 3800).replace(/[\\\\"]/g, '')}"}`

const cases = [
  build('leaf-small', small, { l: 0, i: 12 }, view(8, readme)),
  build('merge', twoLines.join(' | '), { l: 1, i: 6 }, view(24, readme)),
  build('leaf-toolcall', small, { l: 0, i: 40 }, view(12, readme), { i: 39, text: toolCall }),
  build('leaf-big', paste, { l: 0, i: 88 }, bigView),
]

mkdirSync(outDir, { recursive: true })
for (const c of cases) {
  writeFileSync(join(outDir, `${c.name}.json`), JSON.stringify(c, null, 1))
  console.log(`${c.name.padEnd(14)} source=${String(c.source_bytes).padStart(6)}B context=${String(c.context_bytes).padStart(6)}B task=${String(c.task_bytes).padStart(6)}B`)
}
console.log('system prompt bytes:', Buffer.byteLength(COMPACT))

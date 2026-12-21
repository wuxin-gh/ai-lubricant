// 把渲染好的工件推到创空间仓库（git push）。对应 `user_platform/studio_deploy.py::push_files`，
// 口径一致：
//
// * 令牌**不进 argv、不进环境变量**（会被 ps / /proc/<pid>/environ 看到），写进 0600 临时
//   git 配置文件，用 GIT_CONFIG_GLOBAL 指过去。
// * 不 clone：git init + fetch 现有 master（空仓库 fetch 失败视为首次），覆写文件，push
//   HEAD:master —— 不依赖本地分支名，空/非空都成立。
// * 每次推送是整仓覆盖：渲染出的文件是唯一真相。
// * 仓库自带的 .gitattributes 可能标了 LFS：把 lfs filter 短路成 cat，且 git-lfs 永不 smudge。
import { spawn } from 'node:child_process'
import { mkdtemp, mkdir, writeFile, chmod, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'

export class StudioPushError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'StudioPushError'
  }
}

export type GitRunner = (args: string[], options: { cwd: string; env: NodeJS.ProcessEnv }) => Promise<{ code: number; stdout: string; stderr: string }>

export const defaultGitRunner: GitRunner = (args, { cwd, env }) =>
  new Promise((resolve) => {
    const child = spawn('git', args, { cwd, env, stdio: ['ignore', 'pipe', 'pipe'] })
    let stdout = ''
    let stderr = ''
    child.stdout.on('data', (chunk: Buffer) => (stdout += chunk.toString('utf8')))
    child.stderr.on('data', (chunk: Buffer) => (stderr += chunk.toString('utf8')))
    const timer = setTimeout(() => child.kill(), 180_000)
    child.on('error', (error) => {
      clearTimeout(timer)
      resolve({ code: 127, stdout, stderr: String(error) })
    })
    child.on('close', (code) => {
      clearTimeout(timer)
      resolve({ code: code ?? 1, stdout, stderr })
    })
  })

export function studioRepoUrl(owner: string, repo: string): string {
  return `https://www.modelscope.cn/studios/${owner}/${repo}.git`
}

/** 抹掉输出里可能出现的令牌（明文与 base64 Basic 两种形态）。 */
export function redact(text: string, token: string): string {
  let out = (text || '').trim()
  if (token) {
    out = out.split(token).join('***')
    out = out.split(Buffer.from(`oauth2:${token}`).toString('base64')).join('***')
  }
  return out.slice(0, 600)
}

/** 临时全局 git 配置：Authorization 头 + 非交互 + LFS 短路。调用方负责 unlink。 */
export async function writeGitConfig(token: string): Promise<string> {
  const basic = Buffer.from(`oauth2:${token}`, 'utf8').toString('base64')
  const dir = await mkdtemp(join(tmpdir(), 'orca-studio-'))
  const path = join(dir, 'gitconfig')
  await writeFile(
    path,
    `[http]\n\textraHeader = Authorization: Basic ${basic}\n` +
      `[user]\n\tname = Orca Studio Plugin\n\temail = studio-plugin@orca.local\n` +
      `[safe]\n\tdirectory = *\n` +
      `[filter "lfs"]\n\tclean = cat\n\tsmudge = cat\n\trequired = false\n` +
      `[credential]\n\thelper =\n`,
    { mode: 0o600 }
  )
  await chmod(path, 0o600)
  return path
}

export function gitEnv(configPath: string): NodeJS.ProcessEnv {
  return {
    ...process.env,
    GIT_CONFIG_GLOBAL: configPath,
    GIT_CONFIG_NOSYSTEM: '1',
    GIT_TERMINAL_PROMPT: '0',
    GIT_ASKPASS: '/usr/bin/true',
    GIT_LFS_SKIP_SMUDGE: '1'
  }
}

export interface PushOptions {
  owner: string
  repo: string
  token: string
  files: Record<string, string>
  commitMessage?: string
  runGit?: GitRunner
}

/**
 * 推送到创空间仓库。返回 `{ pushed }`：内容没变时 `pushed=false`（已是目标状态，不是错误）。
 */
export async function pushFiles(options: PushOptions): Promise<{ pushed: boolean; repoUrl: string }> {
  const { owner, repo, token, files } = options
  if (!owner || !repo) throw new StudioPushError('创空间 owner / 名称不能为空')
  if (!token) throw new StudioPushError('ModelScope 访问令牌为空')
  if (!Object.keys(files).length) throw new StudioPushError('没有可推送的文件')
  const runGit = options.runGit ?? defaultGitRunner
  const repoUrl = studioRepoUrl(owner, repo)
  const configPath = await writeGitConfig(token)
  const env = gitEnv(configPath)
  const workdir = await mkdtemp(join(tmpdir(), 'orca-studio-work-'))
  const git = async (args: string[], allowFail = false): Promise<{ code: number; stdout: string; stderr: string }> => {
    const result = await runGit(['-c', 'core.autocrlf=false', ...args], { cwd: workdir, env })
    if (result.code !== 0 && !allowFail) {
      const detail = redact(result.stderr || result.stdout || `exit ${result.code}`, token)
      throw new StudioPushError(`git ${args.slice(0, 2).join(' ')} 失败：${detail}`)
    }
    return result
  }
  try {
    await git(['init', '-q'])
    await git(['remote', 'add', 'origin', repoUrl])
    const fetched = await git(['fetch', '-q', '--depth=1', 'origin', 'master'], true)
    if (fetched.code === 0) {
      await git(['reset', '-q', '--hard', 'FETCH_HEAD'])
    }
    for (const [relPath, content] of Object.entries(files)) {
      const target = join(workdir, relPath)
      await mkdir(dirname(target), { recursive: true })
      await writeFile(target, content, { encoding: 'utf8' })
      if (relPath.endsWith('.sh')) await chmod(target, 0o755)
    }
    await git(['add', '-A'])
    for (const relPath of Object.keys(files)) {
      if (relPath.endsWith('.sh')) await git(['update-index', '--chmod=+x', '--', relPath])
    }
    const diff = await git(['diff', '--cached', '--quiet'], true)
    if (diff.code === 0) return { pushed: false, repoUrl }
    await git(['commit', '-q', '-m', options.commitMessage || 'chore(studio): 更新 Orca 创空间部署文件'])
    await git(['push', '-q', 'origin', 'HEAD:master'])
    return { pushed: true, repoUrl }
  } finally {
    await rm(workdir, { recursive: true, force: true }).catch(() => {})
    await rm(dirname(configPath), { recursive: true, force: true }).catch(() => {})
  }
}

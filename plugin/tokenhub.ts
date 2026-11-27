/**
 * TokenHub v3 — opencode V2 插件（本地控制 API + 额度条生命周期托管）
 *
 * 适配：opencode 2.x 插件 API。V2 的插件默认导出 { id, setup }，setup 返回
 * 清理函数；V1 的函数式插件（返回 hooks 对象）在 V2 中不会被调用。
 *
 * 约束：
 *  - 仅使用 node:* 内建模块；不依赖 Bun.* / $ / 任何 npm 包。
 *  - 纯可擦除 TS（无 enum/namespace/参数属性），Node 类型剥离可直接 import。
 *  - 模块顶层无副作用（全部逻辑在 setup 内 try/catch），加载失败绝不影响 opencode 启动。
 *
 * V2 加载语义（packages/core/src/plugin/module.ts 实证）：
 *  - 默认导出必须是 { id, setup } 或 { id, effect }；Plugin.define 只是恒等函数，
 *    因此这里用 `import type` 只取类型，运行时不依赖 @opencode/plugin 的解析。
 *  - 独立 .ts 文件仍被 auto-discovery 接纳（legacy standalone server source）。
 *  - setup 返回的清理函数在插件卸载/热重载时执行；钩子注册随插件作用域自动回收。
 */

import type { Plugin } from "@opencode/plugin";
import { spawn, type ChildProcess } from "node:child_process";
import {
  createServer,
  type Server,
  type IncomingMessage,
  type ServerResponse,
} from "node:http";
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { basename, dirname, join } from "node:path";
import { homedir } from "node:os";
import { randomBytes } from "node:crypto";

const VERSION = "3.1.0";
const AUTH_FIELD = "opencode-go";
const KEY_PREFIXES = ["sk-", "oc_sk_"] as const;

/** 密钥合法性：sk- 或 oc_sk_ 开头均有效（新旧 opencode 密钥格式兼容）。 */
function isValidKey(key: string): boolean {
  return KEY_PREFIXES.some((p) => key.startsWith(p));
}
const MAX_BODY_BYTES = 4096;
const BACKUP_KEEP = 5;

type SwitchResult = { ok: boolean; method: "file"; error?: string };

/**
 * exe 路径解析（TH-06）：TOKENHUB_EXE 显式覆盖 → 正式安装目录
 * （%LOCALAPPDATA%\TokenHub）→ 仓库开发目录（插件同级的 ../dist）。
 * 正式安装优先于开发产物，避免开发目录存在时误用旧版本。
 */
function resolveExePath(): string | null {
  const candidates: (string | undefined)[] = [
    process.env.TOKENHUB_EXE,
    process.env.LOCALAPPDATA
      ? join(process.env.LOCALAPPDATA, "TokenHub", "TokenHub.exe")
      : undefined,
    join(import.meta.dirname, "..", "dist", "TokenHub.exe"),
  ];
  for (const c of candidates) {
    if (!c) continue;
    try {
      if (existsSync(c)) return c;
    } catch {
      /* ignore */
    }
  }
  return null;
}

/** 读取 JSON 文件并容忍 UTF-8 BOM（外部工具如 PowerShell 可能写入 BOM）。 */
function readJsonFile(path: string): unknown {
  let raw = readFileSync(path, "utf8");
  if (raw.charCodeAt(0) === 0xfeff) raw = raw.slice(1);
  return JSON.parse(raw);
}

/**
 * auth.json 路径解析（spec §3.2）：
 * OPENCODE_AUTH_PATH(测试) → XDG_DATA_HOME → ~/.local/share → ~/.opencode；
 * 优先选择"存在且包含 opencode-go 字段"的文件；都不存在则用第 1 项。
 * opencode 2.x 仍沿用同一路径与 {"opencode-go":{"type":"api","key":...}} 结构。
 */
function resolveAuthPath(): string {
  const candidates: string[] = [];
  const envPath = process.env.OPENCODE_AUTH_PATH;
  if (envPath) candidates.push(envPath);
  const xdg = process.env.XDG_DATA_HOME;
  if (xdg) candidates.push(join(xdg, "opencode", "auth.json"));
  const home = homedir();
  candidates.push(join(home, ".local", "share", "opencode", "auth.json"));
  candidates.push(join(home, ".opencode", "auth.json"));

  const existing: string[] = [];
  for (const c of candidates) {
    try {
      if (existsSync(c)) existing.push(c);
    } catch {
      /* ignore */
    }
  }
  if (existing.length === 0) return candidates[0];
  for (const c of existing) {
    try {
      const parsed = readJsonFile(c);
      if (
        parsed &&
        typeof parsed === "object" &&
        !Array.isArray(parsed) &&
        (parsed as Record<string, unknown>)[AUTH_FIELD]
      ) {
        return c;
      }
    } catch {
      /* ignore */
    }
  }
  return existing[0];
}

/** 备份保留最近 N 份，清理更旧的 */
function pruneBackups(target: string, keep: number): void {
  try {
    const dir = dirname(target);
    const prefix = basename(target) + ".tokenhub.bak-";
    const entries = readdirSync(dir)
      .filter((n) => n.startsWith(prefix))
      .sort()
      .reverse();
    for (const old of entries.slice(keep)) {
      try {
        rmSync(join(dir, old), { force: true });
      } catch {
        /* ignore */
      }
    }
  } catch {
    /* ignore */
  }
}

/**
 * 恢复到变更前状态（R3-01/R3-02/R2-04 镜像，与 Python 端 _rollback 语义一致）。
 * - R3-01：仅在原文件本不存在（existed=false）时允许删除新文件；
 *   原文件存在而备份缺失 → 保留现状，返回失败。
 * - R3-02：恢复成功判定 = 恢复后内容与备份一致（字节级 Buffer.equals），
 *   不依赖原文件是否含 opencode-go 字段；备份不可解析/恢复写入失败明确失败。
 * - R2-04：恢复永不消耗备份（copyFileSync + 同目录临时文件 + renameSync）。
 * 任何失败返回 ok:false 并附与文件实际状态一致的提示（引用备份路径前核对存在性）。
 */
function tryRestoreAuthFile(
  target: string,
  backupPath: string | null,
  existed: boolean,
): { ok: boolean; hint?: string } {
  const failMsg = (): string =>
    existsSync(backupPath ?? "")
      ? `恢复失败，状态待确认；备份位于 ${backupPath}`
      : "恢复失败，状态待确认";
  if (backupPath && existsSync(backupPath)) {
    let backupBytes: Buffer;
    try {
      backupBytes = readFileSync(backupPath);
    } catch {
      return { ok: false, hint: failMsg() };
    }
    // 备份必须可解析（不可解析 → 明确失败，不判成功）
    try {
      JSON.parse(backupBytes.toString("utf8").replace(/^\uFEFF/, ""));
    } catch {
      return { ok: false, hint: failMsg() };
    }
    const tmp = `${target}.tokenhub.restoretmp-${randomBytes(4).toString("hex")}`;
    try {
      copyFileSync(backupPath, tmp);
      renameSync(tmp, target);
    } catch (e) {
      try {
        rmSync(tmp, { force: true });
      } catch {
        /* ignore */
      }
      return {
        ok: false,
        hint: existsSync(backupPath)
          ? `恢复失败，状态待确认；备份位于 ${backupPath}`
          : `恢复失败，状态待确认（${e instanceof Error ? e.message : String(e)}）`,
      };
    }
    try {
      const nowBytes = readFileSync(target);
      if (nowBytes.equals(backupBytes)) {
        return { ok: true };
      }
    } catch {
      /* fallthrough */
    }
    return { ok: false, hint: failMsg() };
  }
  if (!existed) {
    try {
      rmSync(target, { force: true });
      if (!existsSync(target)) return { ok: true };
    } catch {
      /* fallthrough */
    }
    return { ok: false, hint: "恢复失败，状态待确认" };
  }
  return { ok: false, hint: "恢复失败，状态待确认" };
}

/**
 * 直写 auth.json（spec §3.2）：备份 + 临时文件 + rename 原子替换 + 读回校验 + 失败回滚。
 * 仅修改 opencode-go 字段，保留其他键。V2 插件运行在 server 进程内，不再走 HTTP 切换通道，
 * 因此切换统一走本文件通道（opencode 2.x 仍读取同一份 auth.json）。
 */
function writeAuthFile(key: string): SwitchResult {
  const target = resolveAuthPath();
  const dir = dirname(target);
  let data: Record<string, unknown> = {};
  let existed = false;
  let backupPath: string | null = null;

  try {
    if (existsSync(target)) {
      existed = true;
      const parsed = readJsonFile(target);
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { ok: false, method: "file", error: "auth.json 顶层不是对象，拒绝覆盖" };
      }
      data = parsed as Record<string, unknown>;
    }
  } catch (e) {
    return {
      ok: false,
      method: "file",
      error: `读取 auth.json 失败: ${e instanceof Error ? e.message : String(e)}`,
    };
  }

  try {
    if (existed) {
      const ts = new Date().toISOString().replace(/[:.]/g, "-");
      backupPath = `${target}.tokenhub.bak-${ts}`;
      copyFileSync(target, backupPath);
      pruneBackups(target, BACKUP_KEEP);
    } else {
      mkdirSync(dir, { recursive: true });
    }
  } catch (e) {
    return {
      ok: false,
      method: "file",
      error: `备份 auth.json 失败: ${e instanceof Error ? e.message : String(e)}`,
    };
  }

  data[AUTH_FIELD] = { type: "api", key };

  const tmp = `${target}.tokenhub.tmp-${randomBytes(4).toString("hex")}`;
  try {
    writeFileSync(tmp, JSON.stringify(data, null, 2), "utf8");
    renameSync(tmp, target);
  } catch (e) {
    try {
      rmSync(tmp, { force: true });
    } catch {
      /* ignore */
    }
    // TH-03：原子替换失败 = 目标文件未被触碰，原账号未受影响
    return {
      ok: false,
      method: "file",
      error: `写入 auth.json 失败，原账号未受影响: ${e instanceof Error ? e.message : String(e)}`,
    };
  }

  // 读回校验；失败回滚（TH-03：如实报告恢复结果）
  try {
    const back = readJsonFile(target) as Record<string, unknown>;
    const got = back?.[AUTH_FIELD] as { type?: unknown; key?: unknown } | null;
    if (!got || got.type !== "api" || got.key !== key) {
      throw new Error("读回校验失败：opencode-go 字段与写入不一致");
    }
  } catch (e) {
    const restore = tryRestoreAuthFile(target, backupPath, existed);
    const detail = e instanceof Error ? e.message : String(e);
    if (restore.ok) {
      return {
        ok: false,
        method: "file",
        error: `校验 auth.json 失败，已恢复原账号: ${detail}`,
      };
    }
    return {
      ok: false,
      method: "file",
      error: `校验 auth.json 失败，状态待确认（${restore.hint ?? "无可用备份"}）: ${detail}`,
    };
  }
  return { ok: true, method: "file" };
}

function sendJson(res: ServerResponse, code: number, obj: unknown): void {
  try {
    const payload = JSON.stringify(obj);
    res.writeHead(code, {
      "content-type": "application/json; charset=utf-8",
      "content-length": Buffer.byteLength(payload),
    });
    res.end(payload);
  } catch {
    /* ignore */
  }
}

/** POST /switch：校验 token + key（sk- 或 oc_sk_ 开头）→ 直写 auth.json */
function handleSwitch(req: IncomingMessage, res: ServerResponse): void {
  let raw = "";
  let totalBytes = 0;
  let overflow = false;
  // §7.8：按字节累计；超限立即停止拼接（丢弃后续数据），end 时明确拒绝 413
  req.on("data", (chunk: Buffer) => {
    totalBytes += chunk.length;
    if (totalBytes > MAX_BODY_BYTES) {
      overflow = true;
      return;
    }
    raw += chunk.toString("utf8");
  });
  req.on("end", () => {
    void (async () => {
      if (overflow) {
        sendJson(res, 413, { ok: false, error: "body too large" });
        return;
      }
      let body: { key?: unknown };
      try {
        body = JSON.parse(raw || "{}") as { key?: unknown };
      } catch {
        sendJson(res, 400, { ok: false, error: "invalid JSON" });
        return;
      }
      const key = body?.key;
      if (typeof key !== "string" || !isValidKey(key)) {
        sendJson(res, 400, { ok: false, error: "key 必须以 sk- 或 oc_sk_ 开头" });
        return;
      }
      const result = writeAuthFile(key);
      if (result.ok) {
        sendJson(res, 200, { ok: true, method: "file" });
      } else {
        sendJson(res, 200, {
          ok: false,
          method: "file",
          error: result.error ?? "未知错误",
        });
      }
    })().catch((e) => {
      sendJson(res, 500, {
        ok: false,
        error: `switch failed: ${e instanceof Error ? e.message : String(e)}`,
      });
    });
  });
  req.on("error", () => {
    /* ignore */
  });
}

/** 本地控制 HTTP server（127.0.0.1 随机端口，随机 token） */
function startControlServer(): Promise<{ server: Server; port: number; token: string }> {
  return new Promise((resolve, reject) => {
    const token = randomBytes(16).toString("hex");
    const server = createServer((req, res) => {
      if (req.headers["x-tokenhub-token"] !== token) {
        sendJson(res, 401, { ok: false, error: "invalid token" });
        return;
      }
      const url = req.url ?? "/";
      if (req.method === "GET" && url === "/health") {
        sendJson(res, 200, { ok: true, version: VERSION });
        return;
      }
      if (req.method === "POST" && url === "/switch") {
        handleSwitch(req, res);
        return;
      }
      sendJson(res, 404, { ok: false, error: "not found" });
    });
    server.on("error", (e) => reject(e));
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      if (!addr || typeof addr === "string") {
        reject(new Error("无法获取控制端口"));
        return;
      }
      resolve({ server, port: addr.port, token });
    });
  });
}

/** 进程级共享运行时：同一 opencode server 进程内多个插件实例（多窗口/多 location）共用一份。 */
type SharedRuntime = {
  server: Server;
  port: number;
  token: string;
  child: ChildProcess | null;
  refs: number;
};

let shared: SharedRuntime | null = null;

/** 终止子进程树：PyInstaller onefile 的引导进程与真实应用进程是两个进程，需按树终止。 */
function killProcessTree(child: ChildProcess): void {
  if (!child.pid) return;
  try {
    if (process.platform === "win32") {
      spawn("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
        stdio: "ignore",
        windowsHide: true,
      }).on("error", () => {
        /* ignore */
      });
      return;
    }
  } catch {
    /* fallthrough */
  }
  try {
    child.kill();
  } catch {
    /* ignore */
  }
}

/** 拉起 TokenHub.exe；失败仅记录日志，返回 null（安全：额度条可独立运行）。 */
function spawnTokenHub(port: number, token: string): ChildProcess | null {
  if (process.env.TOKENHUB_DISABLE_SPAWN === "1") {
    console.log("[tokenhub] TOKENHUB_DISABLE_SPAWN=1，跳过 spawn");
    return null;
  }
  const exe = resolveExePath();
  if (!exe) {
    console.log("[tokenhub] 未找到 TokenHub.exe，跳过 spawn（安全：额度条可独立运行）");
    return null;
  }
  try {
    const child = spawn(exe, [], {
      env: {
        ...process.env,
        TOKENHUB_MANAGED: "1",
        TOKENHUB_CONTROL_PORT: String(port),
        TOKENHUB_CONTROL_TOKEN: token,
        TOKENHUB_PARENT_PID: String(process.pid),
      },
      stdio: "ignore",
      windowsHide: true,
    });
    child.on("error", (e) => {
      console.error(`[tokenhub] spawn TokenHub.exe 失败: ${e.message}`);
    });
    console.log(`[tokenhub] 已启动 TokenHub.exe（控制端口 ${port}）`);
    return child;
  } catch (e) {
    console.error(
      `[tokenhub] spawn TokenHub.exe 失败: ${e instanceof Error ? e.message : String(e)}`,
    );
    return null;
  }
}

/**
 * V2 插件入口（default export { id, setup }）。
 * setup 全部逻辑 try/catch：任何失败仅 console.error("[tokenhub] ...") 并返回（无清理函数），
 * 绝不影响 opencode 启动。返回的清理函数供 V2 在卸载/热重载时回收控制端口与子进程。
 * 清理函数上附带 control/resolveExe/restoreAuthFile，供冒烟测试断言（不影响 V2 契约）。
 *
 * V2 会按 location 多次加载同一插件（桌面多窗口/多项目）：进程级单例 + 引用计数保证
 * 只起一份控制端口与 TokenHub.exe，最后一个实例卸载时才回收，避免互相误杀。
 */
export default {
  id: "tokenhub",
  async setup(_ctx) {
    let disposed = false;
    try {
      if (!shared) {
        const started = await startControlServer();
        shared = {
          ...started,
          child: spawnTokenHub(started.port, started.token),
          refs: 0,
        };
        console.log(
          `[tokenhub] 控制 API 就绪: http://127.0.0.1:${started.port} token=${started.token.slice(0, 4)}…（密钥不出现在日志）`,
        );
      }

      const rt = shared;
      rt.refs += 1;

      return Object.assign(
        () => {
          if (disposed) return;
          disposed = true;
          rt.refs -= 1;
          if (rt.refs > 0 || shared !== rt) return; // 其他实例仍在使用
          shared = null;
          try {
            rt.server.close();
          } catch (e) {
            console.error(
              `[tokenhub] 关闭控制服务器失败: ${e instanceof Error ? e.message : String(e)}`,
            );
          }
          if (rt.child) {
            try {
              killProcessTree(rt.child);
            } catch (e) {
              console.error(
                `[tokenhub] 终止 TokenHub.exe 失败: ${e instanceof Error ? e.message : String(e)}`,
              );
            }
          }
          console.log("[tokenhub] disposed");
        },
        {
          // 测试辅助（不改变清理函数契约）
          control: { port: rt.port, token: rt.token },
          resolveExe: resolveExePath,
          restoreAuthFile: tryRestoreAuthFile,
        },
      );
    } catch (e) {
      console.error(
        `[tokenhub] 初始化失败（不影响 opencode 启动）: ${e instanceof Error ? e.message : String(e)}`,
      );
      return;
    }
  },
} satisfies Plugin;

/**
 * Computer Use for Windows (ChatGPT-style, local)
 *
 * One persistent Python daemon per session handles all calls, so a tool call
 * costs ~10ms of overhead instead of ~300ms of process startup.
 *
 * Tools:
 *   computer_act        - run a batch of desktop steps, then return one screenshot
 *                         (grid + OCR available; text-based clicking; wait helpers;
 *                          dangerous clicks are confirmed with the user first)
 *   computer_screenshot - look at the screen / a window / a region
 *   computer_window     - list top-level windows
 *   computer_ocr        - read text from the screen (or a window/region)
 *
 * Steps for computer_act:
 *   {"type":"click","x":..,"y":..,"button":"left|right|middle","clicks":1,"modifiers":["ctrl"]}
 *   {"type":"click_text","text":"分发素材到计划","source":"auto|uia|ocr","confirmed":false}
 *   {"type":"move","x":..,"y":..}
 *   {"type":"drag","from_x":..,"from_y":..,"to_x":..,"to_y":..}
 *   {"type":"scroll","direction":"up|down|left|right","amount":3,"x":..,"y":..}
 *   {"type":"type","text":"...","press_enter":true}
 *   {"type":"key","keys":"ctrl+s" | ["ctrl+a","delete"]}
 *   {"type":"window","action":"focus|maximize|minimize|restore|move|close","target":"title or hwnd"}
 *   {"type":"clipboard","action":"get|set","text":"..."}
 *   {"type":"wait","ms":300}
 *   {"type":"wait_for","text":"加载完成","vanish":false,"timeout_ms":3000}
 *   {"type":"wait_idle","stable_ms":300,"timeout_ms":4000}
 *
 * Coordinates: screen = origin + image xy * scale (printed in each screenshot note).
 * Backend: ~/.pi/agent/computer-use/gui.py (Python 3 + pyautogui + Pillow + winsdk OCR + uiautomation).
 */

import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import { StringEnum } from "@earendil-works/pi-ai";
import { Type } from "typebox";

const HOME = homedir();
const HERE = dirname(fileURLToPath(import.meta.url));

function firstExisting(...paths: string[]): string | undefined {
	for (const p of paths) {
		if (p && existsSync(p)) return p;
	}
	return undefined;
}

// Backend lookup, in order:
//   1. PI_COMPUTER_USE_PY
//   2. ~/.pi/agent/computer-use/gui.py           (installed layout)
//   3. <this folder>/gui.py                      (dev / cloned repo layout)
//   4. ~/.pi/agent/extensions/pi-computer-use/src/gui.py  (cloned into extensions dir)
const GUI_PY =
	firstExisting(
		process.env.PI_COMPUTER_USE_PY ?? "",
		join(HOME, ".pi", "agent", "computer-use", "gui.py"),
		join(HERE, "gui.py"),
		join(HERE, "src", "gui.py"),
	) ?? join(HOME, ".pi", "agent", "computer-use", "gui.py");

const SETTINGS_PATH =
	firstExisting(
		process.env.PI_COMPUTER_USE_SETTINGS ?? "",
		join(HOME, ".pi", "agent", "computer-use", "settings.json"),
		join(HERE, "settings.json"),
		join(HERE, "src", "settings.json"),
	) ?? join(HOME, ".pi", "agent", "computer-use", "settings.json");
const PYTHON_CANDIDATES = [
	process.env.PI_COMPUTER_USE_PYTHON,
	"python",
	"python3",
	join(HOME, "AppData", "Local", "Programs", "Python", "Python312", "python.exe"),
	join(HOME, "AppData", "Local", "Programs", "Python", "Python311", "python.exe"),
	join(HOME, "AppData", "Local", "Programs", "Python", "Python313", "python.exe"),
].filter((v): v is string => Boolean(v));

interface RunResult {
	ok: boolean;
	error?: string;
	[key: string]: unknown;
}

const DEFAULT_SETTINGS = {
	confirmText: ["删除", "清空", "提交", "发送", "支付", "付款", "购买", "下单",
		"分配", "批量", "结束", "暂停", "移除", "重置", "覆盖", "解绑"],
	dangerKeys: ["alt+f4", "winleft+d", "winleft+l", "ctrl+w"],
};

function loadSettings(): typeof DEFAULT_SETTINGS {
	try {
		if (!existsSync(SETTINGS_PATH)) return { ...DEFAULT_SETTINGS };
		const raw = JSON.parse(readFileSync(SETTINGS_PATH, "utf8")) as Partial<typeof DEFAULT_SETTINGS>;
		return {
			confirmText: Array.isArray(raw.confirmText) ? raw.confirmText : DEFAULT_SETTINGS.confirmText,
			dangerKeys: Array.isArray(raw.dangerKeys) ? raw.dangerKeys : DEFAULT_SETTINGS.dangerKeys,
		};
	} catch {
		return { ...DEFAULT_SETTINGS };
	}
}

// ---------------------------------------------------------------------------
// Persistent daemon: python gui.py --serve
// ---------------------------------------------------------------------------

interface Pending {
	resolve: (value: RunResult) => void;
}

class Backend {
	private proc: ChildProcessWithoutNullStreams | null = null;
	private buffer = "";
	private queue: Pending[] = [];
	private pythonIndex = 0;
	private starting = false;

	private ensure(): boolean {
		if (this.proc && !this.proc.killed) return true;
		while (this.pythonIndex < PYTHON_CANDIDATES.length) {
			const python = PYTHON_CANDIDATES[this.pythonIndex];
			let child: ChildProcessWithoutNullStreams;
			try {
				child = spawn(python, [GUI_PY, "--serve"], {
					windowsHide: true,
					stdio: ["pipe", "pipe", "pipe"],
				});
			} catch {
				this.pythonIndex++;
				continue;
			}
			this.proc = child;
			this.buffer = "";
			child.stdout.setEncoding("utf8");
			child.stdout.on("data", (chunk: string) => this.onData(chunk));
			child.stderr.on("data", () => {});
			child.on("exit", () => this.onExit(child));
			child.on("error", () => this.onExit(child));
			return true;
		}
		return false;
	}

	private onExit(child: ChildProcessWithoutNullStreams) {
		if (this.proc !== child) return;
		this.proc = null;
		this.starting = false;
		this.pythonIndex = Math.min(this.pythonIndex + 1, PYTHON_CANDIDATES.length - 1);
		const waiting = this.queue.splice(0);
		for (const p of waiting) p.resolve({ ok: false, error: "computer-use backend exited" });
	}

	private onData(chunk: string) {
		this.buffer += chunk;
		let idx: number;
		while ((idx = this.buffer.indexOf("\n")) >= 0) {
			const line = this.buffer.slice(0, idx).trim();
			this.buffer = this.buffer.slice(idx + 1);
			if (!line) continue;
			const pending = this.queue.shift();
			if (!pending) continue;
			try {
				pending.resolve(JSON.parse(line) as RunResult);
			} catch {
				pending.resolve({ ok: false, error: `bad backend output: ${line.slice(0, 200)}` });
			}
		}
	}

	request(command: string, args: Record<string, unknown>, timeoutMs = 30000): Promise<RunResult> {
		if (!this.ensure() || !this.proc) {
			return Promise.resolve({ ok: false, error: "python backend not available" });
		}
		const proc = this.proc;
		return new Promise((resolve) => {
			let timer: ReturnType<typeof setTimeout> | undefined;
			const entry: Pending = {
				resolve: (value: RunResult) => {
					if (timer) clearTimeout(timer);
					resolve(value);
				},
			};
			this.queue.push(entry);
			timer = setTimeout(() => {
				const i = this.queue.indexOf(entry);
				if (i >= 0) this.queue.splice(i, 1);
				// Kill and restart a hung backend
				try {
					proc.kill();
				} catch {
					// ignore
				}
				resolve({ ok: false, error: `computer-use backend timeout after ${timeoutMs}ms` });
			}, timeoutMs);
			try {
				proc.stdin.write(`${JSON.stringify({ command, args })}\n`);
			} catch (error) {
				if (timer) clearTimeout(timer);
				this.queue.pop();
				resolve({ ok: false, error: error instanceof Error ? error.message : String(error) });
			}
		});
	}

	shutdown() {
		if (this.proc) {
			try {
				this.proc.stdin.end();
				this.proc.kill();
			} catch {
				// ignore
			}
			this.proc = null;
		}
	}
}

// ---------------------------------------------------------------------------
// Tool result helpers
// ---------------------------------------------------------------------------

function textResult(text: string, details: Record<string, unknown> = {}) {
	return { content: [{ type: "text" as const, text }], details };
}

function errorResult(text: string, details: Record<string, unknown> = {}) {
	return { content: [{ type: "text" as const, text: `Error: ${text}` }], details, isError: true };
}

function screenshotBlock(meta: Record<string, unknown> | undefined) {
	if (!meta) return undefined;
	const path = String(meta.path ?? "");
	if (!path) return undefined;
	try {
		const bytes = readFileSync(path);
		return [
			{ type: "image" as const, data: bytes.toString("base64"), mimeType: "image/jpeg" },
			{ type: "text" as const, text: String(meta.note ?? "") },
		];
	} catch {
		return undefined;
	}
}

const GUIDELINES = [
	"Prefer computer_act: put every click, type, key, scroll and wait you are confident about into its steps array; one call returns the resulting screenshot.",
	"Use computer_act {\"grid\":true} when estimating pixel coordinates; the red grid lines are labeled in image pixels (default grid is on at step 100).",
	"Use {\"type\":\"click_text\",\"text\":\"...\"} to click something by its visible text instead of guessing coordinates; OCR locates it and the click is confirmed with the user when the text contains a destructive word.",
	"After a click that opens a panel or loads data, add {\"type\":\"wait_idle\"} or {\"type\":\"wait_for\",\"text\":\"...\"} before the screenshot instead of guessing a fixed sleep.",
	"Use computer_ocr to read numbers or lists from the screen without taking a screenshot; it returns text with screen coordinates.",
	"If an app hides when unfocused, focus it in the same computer_act batch and capture the full screen instead of the window.",
	"Prefer keyboard shortcuts (key steps) over clicking when they are known, e.g. ctrl+l for an address bar, ctrl+f for in-page search, ctrl+0 to reset zoom.",
	"Use computer_window list to discover exact window titles; pass the hwnd when several windows match.",
	"Never assume a destructive action (delete, submit, send, assign) succeeded without a screenshot; when computer_act reports needs_confirmation, ask the user before re-issuing with confirmed=true.",
	"Use computer_act {\"continue_on_error\":true} when some steps are optional (e.g. dismiss a popup if present); without it the batch stops at the first failed step.",
	"Use loop/repeat/if steps to run many similar interactions in one call: loop substitutes {item} in nested steps, repeat with until stops when a condition becomes true, if branches on {if_text} / {if_not_text}.",
	"Use click_text with index / within / near when the same label appears many times (lists, tables); use scroll_to to wheel until a text appears.",
	"A colored frame and cursor ring appear on screen while computer_act is running; that is the agent indicator, not a problem.",
];

export default function computerUseExtension(pi: ExtensionAPI) {
	const backend = new Backend();

	pi.on("session_start", () => {
		backend.request("ping", {}, 5000).catch(() => {});
	});
	pi.on("session_shutdown", () => {
		backend.shutdown();
	});

	const STEP = Type.Object({
		type: StringEnum([
			"click", "click_text", "move", "drag", "scroll", "type", "key",
			"window", "clipboard", "wait", "wait_for", "wait_idle",
			"loop", "if", "repeat", "scroll_to",
		] as const),
		x: Type.Optional(Type.Number()),
		y: Type.Optional(Type.Number()),
		from_x: Type.Optional(Type.Number()),
		from_y: Type.Optional(Type.Number()),
		to_x: Type.Optional(Type.Number()),
		to_y: Type.Optional(Type.Number()),
		button: Type.Optional(Type.String()),
		clicks: Type.Optional(Type.Number()),
		modifiers: Type.Optional(Type.Array(Type.String())),
		direction: Type.Optional(Type.String()),
		amount: Type.Optional(Type.Number()),
		text: Type.Optional(Type.String()),
		method: Type.Optional(Type.String()),
		press_enter: Type.Optional(Type.Boolean()),
		confirmed: Type.Optional(Type.Boolean({ description: "Set true after the user approved a destructive click_text" })),
		source: Type.Optional(Type.String({ description: "click_text: auto | uia | ocr" })),
		offset_x: Type.Optional(Type.Number()),
		offset_y: Type.Optional(Type.Number()),
		vanish: Type.Optional(Type.Boolean({ description: "wait_for: wait until text disappears" })),
		timeout_ms: Type.Optional(Type.Number()),
		stable_ms: Type.Optional(Type.Number({ description: "wait_idle: how long the screen must stay still" })),
		keys: Type.Optional(Type.Union([Type.String(), Type.Array(Type.String())])),
		action: Type.Optional(Type.String()),
		target: Type.Optional(Type.String()),
		confirm: Type.Optional(Type.Boolean()),
		ms: Type.Optional(Type.Number()),
		settle_ms: Type.Optional(Type.Number({ description: "Extra wait before the final screenshot" })),
		index: Type.Optional(Type.Number({ description: "click_text: which match to click (0-based)" })),
		within: Type.Optional(Type.Array(Type.Number(), { description: "click_text/wait_for: [x,y,w,h] search box in screen px" })),
		near: Type.Optional(Type.Array(Type.Number(), { description: "click_text: [x,y] prefer the match closest to this point" })),
		items: Type.Optional(Type.Array(Type.Unknown(), { description: "loop: values substituted for {item} in the loop steps" })),
		steps: Type.Optional(Type.Array(Type.Unknown()), { description: "loop/repeat/if: nested step list" }),
		condition: Type.Optional(Type.Unknown(), { description: "if: {if_text} or {if_not_text}" }),
		then: Type.Optional(Type.Array(Type.Unknown())),
		"else": Type.Optional(Type.Array(Type.Unknown())),
		count: Type.Optional(Type.Number({ description: "repeat: number of iterations" })),
		until: Type.Optional(Type.Unknown(), { description: "repeat: stop early when this condition is true" }),
		max_scrolls: Type.Optional(Type.Number({ description: "scroll_to: maximum wheel steps (default 12)" })),
		optional: Type.Optional(Type.Boolean({ description: "scroll_to: do not fail when the text is never found" })),
	},
	{ description: "One desktop step: click/click_text/move/drag/scroll/type/key/window/clipboard/wait/wait_for/wait_idle/loop/if/repeat/scroll_to" });

	const SHOT_OPTS = {
		window: Type.Optional(Type.String({ description: "Focus this window (title substring or hwnd) and capture it at the end" })),
		region: Type.Optional(
			Type.Object({ x: Type.Number(), y: Type.Number(), width: Type.Number(), height: Type.Number() }),
		),
		screenshot: Type.Optional(Type.Boolean({ description: "Capture at the end (default true)" })),
		grid: Type.Optional(Type.Boolean({ description: "Draw a labeled pixel grid on the screenshot (default true)" })),
		grid_step: Type.Optional(Type.Number({ description: "Grid spacing in image pixels (default 100)" })),
		ocr: Type.Optional(Type.Boolean({ description: "Also return OCR text lines of the captured area" })),
		max_dim: Type.Optional(Type.Number({ description: "Longest side of returned image (default 1400)" })),
		quality: Type.Optional(Type.Number({ description: "JPEG quality 1-100 (default 80)" })),
	};

	// ---------------------------------------------------------------- act
	pi.registerTool({
		name: "computer_act",
		label: "Computer act",
		description:
			"Execute a batch of desktop steps (click, click_text, move, drag, scroll, type, key, window, clipboard, wait, wait_for, wait_idle) in order, " +
			"then return a screenshot of the result with a labeled pixel grid. This is the main computer-use tool. " +
			"Destructive text clicks are confirmed with the user first.",
		promptSnippet: "Run desktop steps in one batch and get the resulting screenshot",
		promptGuidelines: GUIDELINES,
		parameters: Type.Object({
			steps: Type.Array(STEP, { description: "Steps to perform in order" }),
			continue_on_error: Type.Optional(Type.Boolean({ description: "Keep running the remaining steps after one fails (default false: stop at the first failure)" })),
			retries: Type.Optional(Type.Record(Type.String(), Type.Number(), { description: 'Per-type retry count, e.g. {"click_text":2} or {"*":2}' })),
			overlay: Type.Optional(Type.Boolean({ description: "Show the activity frame + cursor ring while acting (default true)" })),
			overlay_ms: Type.Optional(Type.Number({ description: "How long the frame stays visible in ms (default 4000)" })),
			...SHOT_OPTS,
		}),
		executionMode: "sequential",
		async execute(_id, params, signal, _onUpdate, ctx) {
			const settings = loadSettings();
			// Pre-check dangerous keys on the user's behalf.
			const keySteps = params.steps.filter(
				(s) => s.type === "key" && typeof s.keys === "string" && settings.dangerKeys.includes(s.keys.toLowerCase().replace(/\s+/g, "")),
			);
			if (keySteps.length > 0) {
				const ok = await confirmDestructive(ctx, "Dangerous shortcut", `Run ${keySteps.map((s) => s.keys).join(", ")}?`);
				if (!ok) return errorResult("Blocked by user: dangerous shortcut", {});
			}

			const request = { ...params, grid: params.grid ?? true, max_dim: params.max_dim ?? 1400, quality: params.quality ?? 80 };
			let result = await backend.request("act", request, 90000);
			if (signal?.aborted) return errorResult("aborted", {});

			// Ask the user about a destructive text click, then continue.
			const needs = result.needs_confirmation as { index?: number; label?: string } | undefined;
			if (needs && typeof needs.index === "number") {
				const label = String(needs.label ?? "action");
				const ok = await confirmDestructive(
					ctx,
					"Confirm action",
					`Click “${label}”? This looks like a write operation on the page.`,
				);
				if (!ok) {
					return errorResult(`User declined clicking “${label}”. Nothing was clicked at that step.`, { steps: result.steps });
				}
				// Re-run remaining steps with confirmed on the click_text step, keeping prior side effects.
				const remaining = params.steps.slice(needs.index).map((s, i) =>
					i === 0 && s.type === "click_text" ? { ...s, confirmed: true } : s,
				);
				const retry = await backend.request("act", { ...request, steps: remaining }, 90000);
				const priorSteps = ((result.steps as Array<Record<string, unknown>>) ?? []).filter((s) => s.ok !== false);
				retry.steps = [...priorSteps, ...((retry.steps as Array<Record<string, unknown>>) ?? [])];
				result = retry;
			}

			if (!result.ok && !result.steps) {
				return errorResult(String(result.error ?? "computer_act failed"), result);
			}
			const steps = result.steps as Array<Record<string, unknown>> | undefined;
			const failures = (steps ?? []).filter((s) => s.ok === false);
			const lines = (steps ?? []).map((s) => {
				const { step, type, ok, ...rest } = s;
				return `${ok === false ? "FAIL" : "ok"} #${step} ${type}${Object.keys(rest).length ? " " + JSON.stringify(rest) : ""}`;
			});
			const content: Array<Record<string, unknown>> = [{ type: "text", text: lines.join("\n") || "no steps" }];
			if (failures.length > 0) {
				const errs = (result.errors as string[] | undefined) ?? [String(result.error ?? "a step failed")];
				content.push({ type: "text", text: `Error: ${errs.join(" | ")}` });
			}
			const blocks = screenshotBlock(result.screenshot as Record<string, unknown> | undefined);
			if (blocks) content.push(...blocks);
			if (result.screenshot_error) content.push({ type: "text", text: `screenshot error: ${String(result.screenshot_error)}` });
			return {
				content,
				details: { ok: result.ok, steps, screenshot: result.screenshot },
				isError: failures.length > 0,
			};
		},
	});

	// ---------------------------------------------------------------- screenshot
	pi.registerTool({
		name: "computer_screenshot",
		label: "Screenshot",
		description:
			"Capture the screen, one window, or a region and return the image with a labeled pixel grid. " +
			"Coordinates: screen = origin + image xy * scale. Optionally include OCR lines.",
		promptSnippet: "Capture the screen or a window as an image",
		parameters: Type.Object({
			window: Type.Optional(Type.String({ description: "Window title substring or hwnd; omit for full screen" })),
			focus: Type.Optional(Type.Boolean({ description: "Focus the window before capturing (default true)" })),
			region: Type.Optional(
				Type.Object({ x: Type.Number(), y: Type.Number(), width: Type.Number(), height: Type.Number() }),
			),
			grid: Type.Optional(Type.Boolean({ description: "Draw a labeled pixel grid (default true)" })),
			grid_step: Type.Optional(Type.Number({ description: "Grid spacing in image pixels (default 100)" })),
			ocr: Type.Optional(Type.Boolean({ description: "Also return OCR lines" })),
			max_dim: Type.Optional(Type.Number({ description: "Longest side (default 1400)" })),
		}),
		executionMode: "sequential",
		async execute(_id, params, signal) {
			const request = { ...params, grid: params.grid ?? true, max_dim: params.max_dim ?? 1400 };
			const result = await backend.request("screenshot", request, 30000);
			if (signal?.aborted) return errorResult("aborted", {});
			if (!result.ok) return errorResult(String(result.error ?? "screenshot failed"), result);
			const blocks = screenshotBlock(result);
			if (!blocks) return errorResult("captured but could not read image", result);
			const content: Array<Record<string, unknown>> = [...blocks];
			const ocrLines = result.ocr_lines as string[] | undefined;
			if (ocrLines?.length) content.push({ type: "text", text: `OCR:\n${ocrLines.join("\n")}` });
			return { content, details: result };
		},
	});

	// ---------------------------------------------------------------- ocr
	pi.registerTool({
		name: "computer_ocr",
		label: "Read screen text",
		description:
			"Read text from the screen (or a window / region) with Windows OCR. Returns lines with screen coordinates. " +
			"Use query to filter to lines containing a word. No screenshot is taken.",
		promptSnippet: "Read text from the screen with coordinates",
		parameters: Type.Object({
			window: Type.Optional(Type.String({ description: "Window title substring or hwnd; omit for full screen" })),
			region: Type.Optional(
				Type.Object({ x: Type.Number(), y: Type.Number(), width: Type.Number(), height: Type.Number() }),
			),
			query: Type.Optional(Type.String({ description: "Only return lines containing this text" })),
		}),
		executionMode: "sequential",
		async execute(_id, params, signal) {
			const result = await backend.request("ocr", params, 30000);
			if (signal?.aborted) return errorResult("aborted", {});
			if (!result.ok) return errorResult(String(result.error ?? "ocr failed"), result);
			const lines = (result.lines as Array<Record<string, unknown>>) ?? [];
			const text = lines
				.map((l) => `${String(l.text)} @(${String(l.x)},${String(l.y)}) ${String(l.w)}x${String(l.h)}`)
				.join("\n");
			return textResult(text || "(no text found)", result);
		},
	});

	// ---------------------------------------------------------------- window
	pi.registerTool({
		name: "computer_window",
		label: "Window",
		description:
			"List top-level windows (title, hwnd, pid, rect, minimized, focused). Use the hwnd or a title substring in computer_act steps.",
		parameters: Type.Object({
			limit: Type.Optional(Type.Number({ description: "Max windows returned (default 40)" })),
		}),
		executionMode: "sequential",
		async execute(_id, params, signal) {
			const result = await backend.request("window", { action: "list", limit: params.limit }, 15000);
			if (signal?.aborted) return errorResult("aborted", {});
			if (!result.ok) return errorResult(String(result.error ?? "window list failed"), result);
			const rows = (result.windows as Array<Record<string, unknown>>).map(
				(w) =>
					`${w.focused ? "*" : " "} hwnd=${w.hwnd} pid=${w.pid} rect=${JSON.stringify(w.rect)}${w.minimized ? " minimized" : ""} :: ${w.title}`,
			);
			return textResult(`Windows (${result.count}):\n${rows.join("\n")}`, result);
		},
	});

	// ---------------------------------------------------------------- command
	pi.registerCommand("computer", {
		description: "Check the computer-use backend: /computer status",
		handler: async (args, ctx) => {
			const action = (args || "status").trim();
			if (action === "status") {
				const result = await backend.request("info", {}, 10000);
				if (!result.ok) {
					ctx.ui.notify(`computer-use unavailable: ${result.error}`, "error");
					return;
				}
				const screen = result.screen as Record<string, number>;
				ctx.ui.notify(
					`computer-use ready. Screen ${screen.primary_width}x${screen.primary_height}, dpi ${result.dpi_scale}, windows ${result.windows}. Backend: ${GUI_PY}`,
					"info",
				);
				return;
			}
			if (action === "log") {
				const result = await backend.request("log", { limit: 20 }, 10000);
				if (!result.ok) {
					ctx.ui.notify(`log failed: ${result.error}`, "error");
					return;
				}
				ctx.ui.notify(`${result.count} recent actions in ${result.path}`, "info");
				return;
			}
			if (action === "screenshot") {
				const result = await backend.request("screenshot", { max_dim: 1200, grid: true }, 20000);
				if (!result.ok) {
					ctx.ui.notify(`screenshot failed: ${result.error}`, "error");
					return;
				}
				ctx.ui.notify(`Saved ${result.path}`, "info");
				return;
			}
			ctx.ui.notify("Usage: /computer [status|screenshot|log]", "info");
		},
	});
}

async function confirmDestructive(ctx: ExtensionContext, title: string, message: string): Promise<boolean> {
	try {
		const ui = (ctx as unknown as { ui?: { confirm?: (t: string, m: string) => Promise<boolean> } }).ui;
		const hasUI = (ctx as unknown as { hasUI?: boolean }).hasUI;
		if (hasUI !== false && ui && typeof ui.confirm === "function") {
			return Boolean(await ui.confirm(title, message));
		}
	} catch {
		return false;
	}
	// No interactive UI (e.g. headless): refuse the destructive action.
	return false;
}

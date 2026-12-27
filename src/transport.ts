import { spawn, type ChildProcessWithoutNullStreams as Child } from 'node:child_process';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { randomUUID } from 'node:crypto';

const dir = dirname(fileURLToPath(import.meta.url));
const local = join(dir, '..', '.venv', 'Scripts', 'python.exe');
const runtime = join(dir, '..', 'runtime', 'python', 'python.exe');
const shared = join(homedir(), '.pi', 'agent', 'computer-use', 'venv-v2', 'Scripts', 'python.exe');
const python = process.env.PI_COMPUTER_USE_PYTHON || [local, runtime, shared].find(p => existsSync(p)) || 'python';
type State = 'running' | 'paused' | 'stopped' | 'idle' | 'confirming';
export type Shot = { path?:string; data: string; mimeType?: string; note?: string };
export type Result = { ok: boolean; error?: string; text?: string; screenshot?: Shot; [k: string]: unknown };
type Event = { stage?:string; temporary?: boolean; escaped?:boolean; id: string; event: string; message: string; token: string; state: State; result: Result; step?: string; image?: string };
type Call = { id: string; finish: (r: Result) => void; confirm: (msg: string) => Promise<boolean>; progress: (msg: string) => void; reset: (stage?:string) => void; cancelled: boolean };

function start(file: string, args: string[], receive: (m: any) => void, ended: (p: Child, reason: string) => void) {
  const p = spawn(python, ['-X', 'utf8', '-u', join(dir, file), ...args], { windowsHide: true, cwd: dir, env: { ...process.env, PYTHONIOENCODING: 'utf8' } });
  let err = '';
  p.stderr.setEncoding('utf8').on('data', chunk => { err = (err + chunk).slice(-500); });
  const fail = (e: Error) => { p.kill(); ended(p, e.message); };
  p.on('error', fail); p.stdin.on('error', fail);
  p.once('close', code => ended(p, `${file} exited (${code}): ${err}`));
  createInterface({ input: p.stdout }).on('line', line => {
    try { receive(JSON.parse(line)); } catch { fail(new Error(`${file}: invalid protocol`)); }
  });
  return p;
}
function send(p: Child | undefined, data: object) {
  if (p?.stdin.writable && !p.killed) p.stdin.write(JSON.stringify(data) + '\n');
}

export class Runtime {
  private backend?: Child;
  private panel?: Child;
  private current?: Call;
  state: State = 'idle';
  private intent = '';
  private lastProgressAt = 0;
  private static readonly STALL_MS = 12000;
  private inTurn = false;
  private temporary = false;
  endTurn() {
    if (!this.inTurn) return;
    this.inTurn = false;
    send(this.backend,{control:'end_turn'});
    if (this.state === 'idle') this.publish('本轮结束',{step:''});
  }
  private needObservation = false;
  private publish(message: string, extra: object = {}) {
    send(this.panel, { state: this.state, message, intent: this.intent, ...extra });
  }
  openPanel(report: (msg: string) => void) {
    if (this.panel) return;
    const p = start('panel.py', [], m => {
      if (p !== this.panel) return;
      if (m.control === 'close') { this.panel = undefined; return; }
      if (['pause', 'resume', 'stop'].includes(m.control)) this.control(m.control);
    }, (child, reason) => {
      if (this.panel === child) { this.panel = undefined; report(reason); }
    });
    this.panel = p;
    this.publish('控制台就绪');
  }
  control(action: string) {
    if (action === 'clear') { send(this.panel, { state: 'clear' }); return; }
    if (action === 'resume' && this.current && this.temporary) {
      send(this.backend,{control:'resume'}); return;
    }
    if (action === 'resume' && this.current) { this.publish('中断尚未完成，请稍后再继续'); return; }
    this.temporary = false;
    if (action === 'resume') this.needObservation = true;
    this.inTurn = false;
    this.state = action === 'resume' ? 'idle' : action === 'stop' ? 'stopped' : 'paused';
    if (this.current) {
      this.current.cancelled = true;
      const pending = this.current;
      const deadline = setTimeout(() => { if (pending === this.current) this.backend?.kill(); }, 4000);
      deadline.unref();
    }
    this.publish(action === 'resume' ? '等待重新观察' : '已请求中断');
    send(this.backend, { control: action });
  }
  private receive(m: Event) {
    const call = this.current;
    if (call && m.id === call.id) this.lastProgressAt = Date.now();
    if (m.event === 'state') {
      // A delayed pause/resume acknowledgement for an idle service must not
      // cancel the next request, which can already have been dispatched.
      if (call && call.id !== m.id) return;
      if (m.temporary && (!call || call.cancelled)) return;
      this.state = m.state;
      this.temporary = !!m.temporary;
      if (call && this.temporary) {
        call.reset(); call.progress(m.message);
      } else if (call && ['paused','stopped'].includes(m.state)) {
        call.cancelled = true;
        if (m.escaped) {this.needObservation = true; call.progress(m.message);}
      }
      this.publish(m.message); return;
    }
    if (!call || m.id !== call.id) return;
    if (m.event === 'result') {
      if (!call.cancelled && m.result.screenshot?.data && m.state === 'idle') {
        this.publish('结果画面', {state:'running',image:m.result.screenshot.data});
      }
      if (!call.cancelled) this.state = m.state;
      this.temporary = false;
      if (m.result.reobserve) this.needObservation = true;
      call.finish(call.cancelled ? {ok:false, error:m.result.escaped ? 'human_stop: 用户按 Esc 取消了本次任务。禁止继续或自动恢复。' : 'human_stop: 已中断，请核实最后一步。',last_completed:m.result.last_completed} : m.result);
      return;
    }
    if (call.cancelled) return;
    call.reset(m.stage);
    if (m.event === 'confirm') {
      this.state = 'confirming'; this.publish('等待 Pi 中的人工确认');
      call.progress('等待你在 Pi 中确认，尚未执行');
      void Promise.resolve().then(() => call.confirm(m.message)).catch(() => false).then(allow => {
        if (this.current !== call || call.cancelled) return;
        this.state = 'running';
        send(this.backend, { control:'answer', id:call.id, token:m.token, allow:allow === true });
      });
    } else if (m.event === 'progress') {
      this.publish(m.message, {step:m.step, image:m.image});
      if (!m.image) call.progress(m.message);
    }
  }
  async request(command: string, args: Record<string, unknown>, signal?: AbortSignal, confirm = async (_msg:string) => false, progress = (_msg:string) => {}) : Promise<Result> {
    if (this.current) throw new Error('Computer Use 正在执行其他请求');
    if (signal?.aborted || this.state !== 'idle') throw new Error(this.state === 'paused' ? 'human_stop: 已暂停，用户可说「继续」交还控制' : 'human_stop: 已停止，请勿重试');
    const observation = ['observe','screenshot'].includes(command) || (command === 'browser' && args.action === 'snapshot');
    if (this.needObservation && !observation && ['act','browser','zoom','launch'].includes(command) && !(command==='browser' && args.action==='close')) throw new Error('请先重新观察，禁止重放之前的操作');
    if (!this.backend) {
      const p = start('gui.py', ['--serve'], msg => { if (p === this.backend) this.receive(msg); }, (child, error) => {
        if (child !== this.backend) return;
        this.backend = undefined;
        this.state = 'stopped';
        this.current?.finish({ok:false,error:`${error}；结果未知，请先核实，不要重试`});
      });
      this.backend = p;
    }
    const id = randomUUID();
    if (signal !== undefined || !['info','log','screenshot'].includes(command)) this.inTurn = true;
    this.state = 'running'; this.intent = String(args.intent || command).slice(0,80);
    this.lastProgressAt = Date.now();
    this.publish('开始',{step:''});
    return new Promise(resolve => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      let watchdog: ReturnType<typeof setInterval> | undefined;
      let timedOut = false;
      let checkpoint = '';
      const hardStop = (reason: string) => {
        if (timedOut) return;
        timedOut = true;
        progress(`操作已停滞（${reason}），正在停止`);
        this.state = 'stopped';
        this.needObservation = true;
        send(this.backend, { control:'stop' });
        clearTimeout(timer); clearInterval(watchdog);
        try { this.backend?.kill(); } catch { /* already gone */ }
      };
      const abort = () => {
        if (this.current?.id !== id) return;
        this.current.cancelled = true; this.state = 'paused';
        send(this.backend, { control:'cancel', id });
        clearTimeout(timer);
        timer = setTimeout(() => { if (this.current?.id === id) this.backend?.kill(); }, 4000);
      };
      const reset = (stage?:string) => {
        clearTimeout(timer);
        checkpoint = stage || checkpoint;
        if (checkpoint === 'confirm') return; // user input may take minutes
        clearInterval(watchdog);
        watchdog = setInterval(() => {
          if (this.current?.id !== id || timedOut || checkpoint === 'confirm') return;
          if (Date.now() - this.lastProgressAt > Runtime.STALL_MS) {
            hardStop(`超过 ${Runtime.STALL_MS/1000}s 无任何新进度`);
          }
        }, 1000);
        watchdog.unref();
        const limit = ['title_ocr','verify_frame','prepare_mouse','move','request','input_monitor','guard'].includes(checkpoint) ? 6000 : 15000;
        timer = setTimeout(() => hardStop(`阶段 ${checkpoint || '未知'} 超过 ${limit/1000}s 无新进度`), limit);
      };
      this.current = { id, confirm, progress, reset, cancelled:false, finish: result => {
        if (this.current?.id !== id) return;
        clearTimeout(timer); clearInterval(watchdog); signal?.removeEventListener('abort', abort); this.current = undefined;
        if (this.state === 'stopped' && this.needObservation) this.state = 'idle';
        if (timedOut) {
          result = {ok:false,error:`human_stop: 操作停滞（${checkpoint || command}），已强制停止后端。先核实结果，不要重复点击。`};
        }
        if (result.ok && observation) this.needObservation = false;
        if (this.inTurn && this.state === 'idle' && result.ok) {
          this.publish('正在查看结果…',{state:'running',step:''});
        } else this.publish(result.ok ? '完成' : '未完成，请核实');
        resolve(result);
      }};
      reset(); signal?.addEventListener('abort', abort, {once:true});
      send(this.backend, { id, command, args: {...args, preview: Boolean(this.panel)} });
    });
  }
  shutdown() {
    this.inTurn = this.temporary = false;
    this.current?.finish({ok:false,error:'session closed'});
    for (const p of [this.backend,this.panel]) {
      if (!p) continue;
      send(p,{command:'shutdown',state:'exit'});
      const t = setTimeout(() => p.kill(), 3500); t.unref(); p.once('close', () => clearTimeout(t));
    }
    this.backend = this.panel = undefined; this.state = 'idle'; this.needObservation = false;
  }
}

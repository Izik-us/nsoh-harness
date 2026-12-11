// NSOH VS Code extension: thin client over `nsoh rpc` (JSON lines on stdio). No build step, no dependencies.
const vscode = require('vscode');
const cp = require('child_process');

let proc = null, nextId = 1, out, status;
const pending = new Map();

function rejectAll(err) {
  for (const { rej } of pending.values()) rej(err);
  pending.clear();
}

function workspaceRoot() {
  const f = vscode.workspace.workspaceFolders;
  return f && f[0] ? f[0].uri.fsPath : null;
}

function start() {
  const root = workspaceRoot();
  if (!root) { vscode.window.showWarningMessage('NSOH: open a folder first.'); return false; }
  const cfg = vscode.workspace.getConfiguration('nsoh');
  const args = ['--repo', root];
  // Only override the window when the user set one; otherwise the repository's
  // .nsoh/config.json (or the harness default) decides.
  const numCtx = cfg.get('numCtx');
  if (numCtx) args.push('--num-ctx', String(numCtx));
  if (cfg.get('model')) args.push('--model', cfg.get('model'));
  args.push('rpc');
  const command = cfg.get('command') || 'nsoh';
  // Each process gets its own handlers and read buffer; handlers act on the
  // shared state only while `proc` still refers to *this* process, so a late
  // exit from a restarted harness cannot clear the new one.
  const child = cp.spawn(command, args, { cwd: root });
  proc = child;
  const reader = { buf: '' };
  child.on('error', (e) => {
    out.appendLine('failed to start harness: ' + e.message);
    if (proc !== child) return;
    proc = null;
    rejectAll(new Error(`could not start the harness (${e.message})`));
    status.text = '$(hubot) NSOH: stopped';
    vscode.window.showErrorMessage(`NSOH: could not start "${command}" (${e.message}). Check the nsoh.command setting points at the nsoh executable.`);
  });
  child.stdin.on('error', (e) => out.appendLine('harness stdin: ' + e.message));
  child.stdout.on('data', (d) => onData(reader, d));
  child.stderr.on('data', (d) => out.append(d.toString()));
  child.on('exit', (code) => {
    out.appendLine(`harness exited (${code})`);
    if (proc !== child) return;
    rejectAll(new Error('harness exited'));
    proc = null; status.text = '$(hubot) NSOH: stopped';
  });
  status.text = '$(sync~spin) NSOH: starting';
  return true;
}

function onData(reader, d) {
  reader.buf += d.toString();
  let i;
  while ((i = reader.buf.indexOf('\n')) >= 0) {
    const line = reader.buf.slice(0, i); reader.buf = reader.buf.slice(i + 1);
    if (!line.trim()) continue;
    let m; try { m = JSON.parse(line); } catch { out.appendLine(line); continue; }
    if (!m || typeof m !== 'object' || Array.isArray(m)) { out.appendLine(line); continue; }
    if (m.event) { onEvent(m); continue; }
    const p = pending.get(m.id);
    if (p) { pending.delete(m.id); m.error ? p.rej(new Error(m.error.message || String(m.error))) : p.res(m.result); }
  }
}

function onEvent(m) {
  const d = m.data || {};
  if (m.event === 'step') out.appendLine(`  [${d.n}] ${d.ok ? '✓' : '✗'} ${d.tool}  ${d.summary || ''}`);
  else if (m.event === 'log') out.appendLine(d.msg);
  else if (m.event === 'metrics') {
    status.text = `$(hubot) ${d.model} · ${Number(d.tps).toFixed(0)} tok/s · ctx ${Number(d.ctx_pct).toFixed(0)}%`;
    status.tooltip = d.line;
  }
}

function call(method, params) {
  return new Promise((res, rej) => {
    if (!proc && !start()) return rej(new Error('harness not running'));
    const id = nextId++;
    pending.set(id, { res, rej });
    proc.stdin.write(JSON.stringify({ id, method, params: params || {} }) + '\n');
  });
}

function insideRoot(file, root) {
  if (!root) return false;
  const sep = require('path').sep;
  const base = root.endsWith(sep) ? root : root + sep;
  return file.startsWith(base);
}

function editorContext(useSelection) {
  const ed = vscode.window.activeTextEditor;
  if (!ed) return null;
  const doc = ed.document, root = workspaceRoot() || '';
  const sel = ed.selection;
  const diags = vscode.languages.getDiagnostics(doc.uri).slice(0, 8)
    .map((x) => ({ line: x.range.start.line + 1, message: x.message }));
  return {
    file: insideRoot(doc.uri.fsPath, root) ? doc.uri.fsPath.slice(root.length + 1) : doc.uri.fsPath,
    language: doc.languageId,
    selection: useSelection && !sel.isEmpty ? doc.getText(sel) : '',
    diagnostics: diags,
  };
}

async function showDoc(content, language) {
  const doc = await vscode.workspace.openTextDocument({ content, language });
  await vscode.window.showTextDocument(doc, { preview: true, viewColumn: vscode.ViewColumn.Beside });
}

async function ask(useSelection) {
  const task = await vscode.window.showInputBox({ prompt: 'Ask the NSOH agent', placeHolder: 'e.g. why does CanonicalCHIMERAv2.count_frozen disagree with freeze_pretrained?' });
  if (!task) return;
  out.show(true); out.appendLine(`\n▶ ${task}`);
  await vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: 'NSOH agent working…', cancellable: false }, async () => {
    try {
      const r = await call('ask', { task, editor: editorContext(useSelection) });
      out.appendLine(`■ ${r.stopped} · ${r.steps} steps`);
      await showDoc(`# NSOH answer\n\n${r.answer}\n` + (r.patch ? '\n---\nVerified edits are staged in the sandbox. Run **NSOH: Show Sandbox Patch** to review, **NSOH: Apply Verified Edits** to write them.\n' : ''), 'markdown');
    } catch (e) { vscode.window.showErrorMessage('NSOH: ' + e.message); }
  });
}

function activate(context) {
  out = vscode.window.createOutputChannel('NSOH');
  status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 50);
  status.text = '$(hubot) NSOH'; status.command = 'nsoh.status'; status.show();
  const reg = (id, fn) => context.subscriptions.push(vscode.commands.registerCommand(id, fn));
  reg('nsoh.ask', () => ask(false));
  reg('nsoh.askSelection', () => ask(true));
  reg('nsoh.run', async () => {
    const goal = await vscode.window.showInputBox({ prompt: 'Goal for the full plan → verify → patch pipeline' });
    if (!goal) return;
    out.show(true);
    await vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: 'NSOH pipeline running…' }, async () => {
      try {
        const r = await call('run', { goal });
        await showDoc(r.report + (r.patch ? '\n\n```diff\n' + r.patch + '\n```' : ''), 'markdown');
      } catch (e) { vscode.window.showErrorMessage('NSOH: ' + e.message); }
    });
  });
  reg('nsoh.status', async () => {
    try { const s = await call('status'); out.show(true); out.appendLine(`\n${s.model} · ${s.files} files / ${s.symbols} symbols\n${JSON.stringify(s.model_state)}\n${s.metrics}`); }
    catch (e) { vscode.window.showErrorMessage('NSOH: ' + e.message); }
  });
  reg('nsoh.showPatch', async () => { try { const r = await call('patch'); await showDoc(r.patch || '(no sandbox edits)', 'diff'); } catch (e) { vscode.window.showErrorMessage('NSOH: ' + e.message); } });
  reg('nsoh.applyPatch', async () => {
    const pick = await vscode.window.showWarningMessage('Apply NSOH verified edits to your working tree?', { modal: true }, 'Apply');
    if (pick !== 'Apply') return;
    try { const r = await call('apply'); r.ok ? vscode.window.showInformationMessage('NSOH: edits applied.') : vscode.window.showErrorMessage('NSOH: ' + r.message); }
    catch (e) { vscode.window.showErrorMessage('NSOH: ' + e.message); }
  });
  reg('nsoh.undo', async () => { try { await call('undo'); vscode.window.showInformationMessage('NSOH: sandbox reset.'); } catch (e) { vscode.window.showErrorMessage('NSOH: ' + e.message); } });
  reg('nsoh.restart', async () => { await stop(); start(); });
  context.subscriptions.push(out, status);
}

// Ask the harness to shut down (so it removes its sandbox), wait briefly for it
// to exit, and only then kill it.
function stop(timeoutMs = 3000) {
  const child = proc;
  if (!child) return Promise.resolve();
  proc = null;
  rejectAll(new Error('harness stopped'));
  return new Promise((resolve) => {
    let done = false;
    const finish = () => { if (!done) { done = true; clearTimeout(timer); resolve(); } };
    const timer = setTimeout(() => { try { child.kill(); } catch {} finish(); }, timeoutMs);
    child.once('exit', finish);
    if (child.exitCode !== null) { finish(); return; }
    try { child.stdin.write(JSON.stringify({ id: 0, method: 'shutdown' }) + '\n'); child.stdin.end(); } catch { try { child.kill(); } catch {} finish(); }
  });
}

function deactivate() { return stop(); }

module.exports = { activate, deactivate };

// NSOH VS Code extension: thin client over `nsoh rpc` (JSON lines on stdio). No build step, no dependencies.
const vscode = require('vscode');
const cp = require('child_process');

let proc = null, buf = '', nextId = 1, out, status;
const pending = new Map();

function workspaceRoot() {
  const f = vscode.workspace.workspaceFolders;
  return f && f[0] ? f[0].uri.fsPath : null;
}

function start() {
  const root = workspaceRoot();
  if (!root) { vscode.window.showWarningMessage('NSOH: open a folder first.'); return false; }
  const cfg = vscode.workspace.getConfiguration('nsoh');
  const args = ['--repo', root, '--num-ctx', String(cfg.get('numCtx') || 8192)];
  if (cfg.get('model')) args.push('--model', cfg.get('model'));
  args.push('rpc');
  proc = cp.spawn(cfg.get('command') || 'nsoh', args, { cwd: root });
  proc.on('error', (e) => { out.appendLine('failed to start harness: ' + e.message + ' (is `nsoh` on PATH? set nsoh.command)'); proc = null; });
  proc.stdout.on('data', onData);
  proc.stderr.on('data', (d) => out.append(d.toString()));
  proc.on('exit', (code) => {
    out.appendLine(`harness exited (${code})`);
    for (const { rej } of pending.values()) rej(new Error('harness exited'));
    pending.clear(); proc = null; status.text = '$(hubot) NSOH: stopped';
  });
  status.text = '$(sync~spin) NSOH: starting';
  return true;
}

function onData(d) {
  buf += d.toString();
  let i;
  while ((i = buf.indexOf('\n')) >= 0) {
    const line = buf.slice(0, i); buf = buf.slice(i + 1);
    if (!line.trim()) continue;
    let m; try { m = JSON.parse(line); } catch { out.appendLine(line); continue; }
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

function editorContext(useSelection) {
  const ed = vscode.window.activeTextEditor;
  if (!ed) return null;
  const doc = ed.document, root = workspaceRoot() || '';
  const sel = ed.selection;
  const diags = vscode.languages.getDiagnostics(doc.uri).slice(0, 8)
    .map((x) => ({ line: x.range.start.line + 1, message: x.message }));
  return {
    file: doc.uri.fsPath.startsWith(root) ? doc.uri.fsPath.slice(root.length + 1) : doc.uri.fsPath,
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
  reg('nsoh.restart', () => { if (proc) proc.kill(); proc = null; start(); });
  context.subscriptions.push(out, status);
}

function deactivate() { if (proc) { try { proc.stdin.write(JSON.stringify({ id: 0, method: 'shutdown' }) + '\n'); } catch {} proc.kill(); } }

module.exports = { activate, deactivate };

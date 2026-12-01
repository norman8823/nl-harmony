"""Bounded observations of verification changes, never a verdict or execution gate.

Only canonical branch-owned paths are inspected. Missing ownership/base/source is
unknown. Reports are content-bound evidence in the existing execution directory.
"""
from __future__ import annotations
import ast
from collections import Counter
import difflib
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tokenize

MAX_FILES = 100
MAX_SOURCE = 256 * 1024
MAX_TOTAL = 2 * 1024 * 1024
MAX_OBSERVATIONS = 400
MAX_NOTE = 2800
# Same manifests recognized by project_setup's static component discovery.
CONFIG_NAMES = {'harmony.json', 'package.json', 'pyproject.toml', 'pytest.ini', 'pnpm-lock.yaml', 'yarn.lock', 'package-lock.json'}
COMMENT = re.compile(r'^#\s*(?:noqa\b|type:\s*ignore\b|pyright:\s*ignore\b|pylint:\s*disable\b|ruff:\s*noqa\b|pragma:\s*no\s+cover\b)', re.I)
JS_COMMENT = re.compile(r'^(?://|/\*)\s*(?:eslint-disable(?:-next-line|-line)?\b|@ts-(?:ignore|nocheck)\b)', re.I)


def python_markers(source):
    tree = ast.parse(source)
    tests, markers = {}, []
    def visit(node, parents=()):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = '.'.join((*parents, child.name))
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith('test'):
                    tests[name] = child.lineno
                for dec in getattr(child, 'decorator_list', ()):
                    target = dec.func if isinstance(dec, ast.Call) else dec
                    dotted = ast.unparse(target)
                    if re.search(r'(?:^|\.)(?:skip|skipIf|skipUnless|skipif|xfail|expectedFailure)$', dotted):
                        markers.append(('test-marker', dec.lineno, ast.get_source_segment(source, dec) or dotted))
                visit(child, (*parents, child.name))
            else:
                visit(child, parents)
    visit(tree)
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT and COMMENT.match(tok.string):
            markers.append(('suppression', tok.start[0], tok.string))
    return tests, markers


def javascript_markers(source):
    """Small lexer for existing JS test/comment patterns; strings/templates ignored.

    This is not a JS semantic analyzer. Regex literals are not interpreted; a
    potentially ambiguous slash makes the source unknown rather than clean.
    """
    code, markers, i, line = [], [], 0, 1
    while i < len(source):
        c = source[i]
        if source.startswith(('//', '/*'), i):
            end = source.find('\n', i) if source.startswith('//', i) else source.find('*/', i + 2)
            if end < 0: end = len(source)
            elif source.startswith('/*', i): end += 2
            text = source[i:end]
            if JS_COMMENT.match(text): markers.append(('suppression', line, text))
            code.append('\n' * text.count('\n')); line += text.count('\n'); i = end
        elif c in "'\"`":
            quote, start = c, i
            i += 1
            while i < len(source):
                if source[i] == '\\': i += 2; continue
                if source[i] == quote: i += 1; break
                i += 1
            else: raise ValueError('unterminated JavaScript string')
            text = source[start:i]; code.append(' ' + '\n' * text.count('\n')); line += text.count('\n')
        elif c == '/':
            raise ValueError('JavaScript slash/regex requires manual source review')
        else:
            code.append(c); line += c == '\n'; i += 1
    text = ''.join(code)
    for m in re.finditer(r'\b(?:it|test|describe)\s*\.\s*(?:skip|todo|fixme)\s*\(', text):
        markers.append(('test-marker', text.count('\n', 0, m.start()) + 1, m.group()))
    return {}, markers


def observations(path, before, after):
    """Compare actual source tokens/AST; docs and string examples are not markers."""
    old, new = before or '', after or ''
    suffix = Path(path).suffix
    test_file = Path(path).name.startswith('test_') or bool(re.search(r'(?:\.test|\.spec)\.[cm]?jsx?$', path))
    result = []
    if after is None and test_file:
        result.append(('test-file-removed', 1, 'Test file removed (rename/replacement may be legitimate).'))
    parser = python_markers if suffix == '.py' else javascript_markers if suffix in ('.js', '.jsx', '.mjs', '.cjs') else None
    if parser:
        old_tests, old_markers = parser(old)
        new_tests, new_markers = parser(new)
        if after is not None:
            result += [('test-definition-removed', line, name) for name, line in old_tests.items() if name not in new_tests]
        counts = Counter((rule, text) for rule, _, text in old_markers)
        for rule, line, text in new_markers:
            if counts[rule, text]: counts[rule, text] -= 1
            else: result.append((rule, line, text))
    if Path(path).name in CONFIG_NAMES:
        old_lines, new_lines = old.splitlines(), new.splitlines()
        line = next((i + 1 for i, (a, b) in enumerate(zip(old_lines, new_lines)) if a != b),
                    min(len(old_lines), len(new_lines)) + 1)
        result.append(('validation-config-changed', line, 'Recognized project/check manifest changed; review its validation effect.'))
    return result


def supporting_diff(before, after, rule, line, groups=None):
    old, new = before.splitlines(), after.splitlines()
    removed = rule in ('test-definition-removed', 'test-file-removed')
    if len(old) + len(new) > 2000:
        lines = old if removed else new
        return ('Base-side removed source excerpt:\n' if removed else 'Current-side added source excerpt:\n') + '\n'.join(lines[max(0,line-3):line+3])[:1000]
    if groups is None: groups = list(difflib.SequenceMatcher(None, old, new).get_grouped_opcodes(2))
    for group in groups:
        start, end = (group[0][1], group[-1][2]) if removed else (group[0][3], group[-1][4])
        if not start <= line - 1 < max(end, start + 1): continue
        rows, target = [], 0
        for tag, a, b, c, d in group:
            for sign, lines, offset, side in ([(' ', old[a:b], a, 'both')] if tag == 'equal' else
                    ([('-', old[a:b], a, 'old')] if tag in ('replace','delete') else []) +
                    ([('+', new[c:d], c, 'new')] if tag in ('replace','insert') else [])):
                for i, text in enumerate(lines):
                    if offset + i == line - 1 and (side == ('old' if removed else 'new') or side == 'both'):
                        target = len(rows)
                    rows.append(sign + text)
        header = f'@@ -{group[0][1]+1},{group[-1][2]-group[0][1]} +{group[0][3]+1},{group[-1][4]-group[0][3]} @@'
        return (header + '\n' + '\n'.join(rows[max(0,target-6):target+10]))[:1200]
    return 'Changed source; inspect the recorded base and current file.'


def _git(root, *args):
    result = subprocess.run(['git', '--no-optional-locks', '-C', str(root), *args], capture_output=True, timeout=10)
    if result.returncode: raise ValueError('Git source identity unavailable')
    return result.stdout


def base_source(root, base, path):
    entry = _git(root, 'ls-tree', '-z', base, '--', path).split(b'\0')[0]
    if not entry: return None
    mode, kind, blob = entry.split(b'\t')[0].split()
    if kind != b'blob' or mode == b'120000': raise ValueError('base is not regular source')
    sha = blob.decode()
    if int(_git(root, 'cat-file', '-s', sha)) > MAX_SOURCE: raise ValueError('base source exceeds bound')
    return _git(root, 'cat-file', 'blob', sha).decode('utf-8')


def inspect(board, task_id, settings=None):
    from harmony import task_branches as branches, task_evidence as evidence
    root = Path(board.project_root)
    report = {'kind': 'verification-integrity/v1', 'task_id': task_id, 'state': 'unknown',
              'base': None, 'current': None, 'observations': [], 'unknowns': [],
              'limitations': ['Observations require independent review; renames/replacements may be legitimate.',
                              'No assertion equivalence, threshold proof, alias resolution or general language analysis.']}
    try:
        rec = branches.record(board, task_id) or {}
        base = rec.get('base_sha')
        if not isinstance(base, str) or not re.fullmatch('[a-fA-F0-9]{40,64}', base): raise ValueError('recorded task base unavailable')
        if _git(root, 'cat-file', '-t', base).strip() != b'commit': raise ValueError('recorded base is not a commit')
        report['base'] = base
        head = _git(root, 'rev-parse', '--abbrev-ref', 'HEAD').decode().strip()
        if head != rec.get('name'): raise ValueError('checkout does not match task branch')
        changes = rec.get('changes')
        if not isinstance(changes, dict) or not isinstance(changes.get('owned'), dict):
            raise ValueError('task change ownership unavailable')
        current = evidence.FINGERPRINT(root)
        report['current'] = current
        if not current: raise ValueError('current checkout identity unavailable')
        if any(not isinstance(p, str) for p in changes['owned']): raise ValueError('malformed ownership paths')
        paths = set(changes['owned'])
        checkpoint_versions = {}
        for checkpoint in rec.get('checkpoints') or []:
            if not isinstance(checkpoint, dict) or not isinstance(checkpoint.get('paths'), list) or any(not isinstance(p, str) for p in checkpoint['paths']):
                raise ValueError('malformed checkpoint ownership')
            paths.update(checkpoint['paths'])
            checkpoint_versions.update({p: checkpoint.get('sha') for p in checkpoint['paths']})
        mixed = changes.get('mixed') or {}
        if mixed: report['unknowns'].append(f'{len(mixed)} mixed-ownership paths excluded; ownership requires review')
        if len(paths) > MAX_FILES: raise ValueError('task path count exceeds inspection bound')
        total = 0
        for path in sorted(paths):
            try:
                rel = Path(path)
                if rel.is_absolute() or '..' in rel.parts or not path or path in mixed: raise ValueError('path ownership ambiguous')
                full = root / rel
                if any(p.is_symlink() for p in (full, *full.parents) if p != root.parent) or not full.resolve().is_relative_to(root.resolve()):
                    raise ValueError('linked source excluded')
                if full.exists():
                    if not full.is_file() or full.stat().st_size > MAX_SOURCE: raise ValueError('current source exceeds bound or is not regular')
                    with full.open('rb') as handle: data = handle.read(MAX_SOURCE + 1)
                    if len(data) > MAX_SOURCE: raise ValueError('current source exceeds bound')
                    after = data.decode('utf-8')
                    entry = f"file:{bool(full.stat().st_mode & 0o100)}:{hashlib.sha256(data).hexdigest()}"
                else:
                    after, entry = None, 'deleted'
                if path in changes['owned'] and entry != changes['owned'][path]:
                    raise ValueError('owned source changed outside recorded phase')
                if path not in changes['owned'] and _git(root, 'status', '--porcelain', '--', path).strip():
                    raise ValueError('checkpoint path has unrecorded working-tree changes')
                if path not in changes['owned']:
                    sha = checkpoint_versions.get(path)
                    if not isinstance(sha, str) or not re.fullmatch('[a-fA-F0-9]{40,64}', sha):
                        raise ValueError('checkpoint source identity unavailable')
                    if base_source(root, sha, path) != after:
                        raise ValueError('current source differs from recorded task checkpoint')
                before = base_source(root, base, path)
                total += len((before or '').encode()) + len((after or '').encode())
                if total > MAX_TOTAL: raise ValueError('total source bound exceeded')
                if before == after: continue
                found = observations(path, before, after)
                old_lines, new_lines = (before or '').splitlines(), (after or '').splitlines()
                groups = list(difflib.SequenceMatcher(None, old_lines, new_lines).get_grouped_opcodes(2)) if len(old_lines) + len(new_lines) <= 2000 else []
                # Each observation has bounded support; full canonical base/current remain retrievable.
                for rule, line, detail in found:
                    if len(report['observations']) == MAX_OBSERVATIONS: raise ValueError('observation bound exceeded')
                    report['observations'].append({'rule': rule, 'file': path, 'line': line,
                        'detail': detail[:500], 'diff': supporting_diff(before or '', after or '', rule, line, groups)})
            except (OSError, UnicodeError, ValueError, SyntaxError, RecursionError, tokenize.TokenError, subprocess.SubprocessError) as exc:
                report['unknowns'].append(f'{path}: {str(exc)[:200]}')
                if total > MAX_TOTAL: break
        if evidence.FINGERPRINT(root) != current or branches.record(board, task_id) != rec:
            raise ValueError('checkout or ownership changed during inspection; report is stale')
        report['state'] = 'unknown' if report['unknowns'] else 'observed'
    except (OSError, ValueError, TypeError, AttributeError, branches.BranchError, subprocess.SubprocessError) as exc:
        report['unknowns'].append(str(exc)[:200])
    return report


def reviewer_note(board, task_id, settings=None):
    """One bounded context section; content-bound full report in existing evidence path."""
    report = inspect(board, task_id, settings)
    payload = json.dumps(report, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    path = board.workflow / 'executions' / str(task_id) / f'verification-integrity-{digest}.json'
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload + '\n', encoding='utf-8')
        pointer = path.relative_to(board.workflow).as_posix()
    except OSError:
        pointer = 'unavailable (could not retain report)'
    header = (f'Verification-integrity observations (not a verdict): {report["state"]}; '
              f'base={report["base"]}; current={report["current"]}. '
              f'{len(report["observations"])} observations, {len(report["unknowns"])} unknowns. '
              f'Full report: {pointer} (relative to the canonical Harmony workflow directory containing the checkpoint)\n')
    def clip(text, size):
        return text.encode('utf-8')[:max(0,size)].decode('utf-8', errors='ignore')
    # Reserve all required metadata in bytes, including the full retrievable pointer.
    footer = 'Judge reachability and requirements independently; explanations alone do not settle an observation.\n'
    unknown = ('Unknown: ' + clip('; '.join(report['unknowns']), 250) + '\n') if report['unknowns'] else ''
    lines = []
    for item in report['observations']:
        line = f'- {item["rule"]} {item["file"]}:{item["line"]}: {item["detail"]}\n'
        if len((header + ''.join(lines) + line + unknown + footer).encode()) > MAX_NOTE - 100: break
        lines.append(line)
    overflow = (f'{len(report["observations"])-len(lines)} additional observations in full report.\n'
                if len(lines) < len(report['observations']) else '')
    # Extremely long configured root paths cannot crowd out an explicit unknown/bound notice.
    result = header + ''.join(lines) + unknown + overflow + footer
    return clip(result, MAX_NOTE)

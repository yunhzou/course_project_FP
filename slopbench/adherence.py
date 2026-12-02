"""Static adherence check for the six FP principles on final snapshots.
Reads source only (ast); never imports or runs the generated code."""
import ast, glob, os, statistics as st, csv
IO_NAMES = {'print', 'open', 'input'}
IO_ATTRS = {'write', 'read', 'read_text', 'write_text', 'read_bytes', 'write_bytes', 'mkdir', 'unlink',
            'exit', 'dump', 'load', 'rename', 'replace', 'rmdir', 'iterdir', 'glob', 'rglob', 'walk',
            'exists', 'is_file', 'is_dir', 'stat', 'now', 'utcnow', 'parse_args', 'makedirs', 'remove',
            'copy', 'copy2', 'copyfileobj', 'rmtree', 'listdir', 'scandir', 'touch', 'open', 'flush'}
MUT_ATTRS = {'append', 'extend', 'insert', 'pop', 'remove', 'clear', 'update', 'setdefault', 'add', 'discard', 'sort', 'reverse'}
def analyze(path):
    tree = ast.parse(open(path).read())
    funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    r = dict(funcs=len(funcs), io_funcs=0, mutating_funcs=0, frozen_dc=0, dc=0, enums=0, classes=0,
             raises=0, result_types=0, hof=0, lambdas=0)
    for f in funcs:
        params = {a.arg for a in f.args.args + f.args.kwonlyargs}
        io = mut = False
        for n in ast.walk(f):
            if isinstance(n, ast.Call):
                fn = n.func
                if isinstance(fn, ast.Name) and fn.id in IO_NAMES: io = True
                if isinstance(fn, ast.Attribute):
                    if fn.attr in IO_ATTRS: io = True
                    # mutation of a parameter via method call
                    if fn.attr in MUT_ATTRS and isinstance(fn.value, ast.Name) and fn.value.id in params: mut = True
            if isinstance(n, (ast.Assign, ast.AugAssign)):
                tgts = n.targets if isinstance(n, ast.Assign) else [n.target]
                for t in tgts:
                    base = t
                    while isinstance(base, (ast.Subscript, ast.Attribute)): base = base.value
                    if isinstance(t, (ast.Subscript, ast.Attribute)) and isinstance(base, ast.Name) and base.id in params and base.id != 'self': mut = True
            if isinstance(n, (ast.Global, ast.Nonlocal)): mut = True
        r['io_funcs'] += io; r['mutating_funcs'] += mut
        # higher-order: a parameter annotated Callable, or a parameter that is called
        called = {n.func.id for n in ast.walk(f) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        ann = ' '.join(ast.unparse(a.annotation) for a in f.args.args + f.args.kwonlyargs if a.annotation)
        if 'Callable' in ann or (called & params): r['hof'] += 1
    for n in ast.walk(tree):
        if isinstance(n, ast.Lambda): r['lambdas'] += 1
        if isinstance(n, ast.Raise): r['raises'] += 1
        if isinstance(n, ast.ClassDef):
            r['classes'] += 1
            decs = ' '.join(ast.unparse(d) for d in n.decorator_list)
            bases = ' '.join(ast.unparse(b) for b in n.bases)
            if 'dataclass' in decs:
                r['dc'] += 1
                if 'frozen=True' in decs: r['frozen_dc'] += 1
            if 'Enum' in bases: r['enums'] += 1
            if n.name in ('Ok', 'Err', 'Result', 'Success', 'Failure') or 'Error' in n.name and 'dataclass' in decs: r['result_types'] += 1
    return r
out = []
for d in sorted(glob.glob('outputs/*/')):
    lab = os.path.basename(d.rstrip('/'))
    cks = sorted(glob.glob(d + '*/checkpoint_*/snapshot'), key=lambda p: int(p.split('checkpoint_')[1].split('/')[0]))
    if not cks: continue
    tot = {}
    for py in glob.glob(cks[-1] + '/**/*.py', recursive=True):
        if '/.venv/' in py or '/venv/' in py or 'site-packages' in py or '/tests/' in py or os.path.basename(py).startswith('test_'): continue
        try: a = analyze(py)
        except SyntaxError: continue
        for k, v in a.items(): tot[k] = tot.get(k, 0) + v
    prob = 'forge' if lab.startswith('forge_') else 'file_backup'
    g = lab.replace('forge_', '').rsplit('_r', 1)[0]
    tot.update(problem=prob, group=g, run=lab)
    out.append(tot)
cols = ['funcs', 'io_funcs', 'mutating_funcs', 'dc', 'frozen_dc', 'enums', 'result_types', 'raises', 'hof', 'lambdas']
with open('adherence.csv', 'w', newline='') as fh:
    w = csv.DictWriter(fh, fieldnames=['problem', 'group', 'run'] + cols + ['classes']); w.writeheader(); w.writerows(out)
for prob in ('file_backup', 'forge'):
    print(f'\n== {prob} (final checkpoint, group means)')
    print('group      n funcs  io%  mut%  dataclasses frozen enums result_types raises  hof lambdas')
    for g in ('baseline', 'antislop', 'fp'):
        rs = [r for r in out if r['problem'] == prob and r['group'] == g]
        m = lambda k: st.mean(r[k] for r in rs)
        iop = st.mean(r['io_funcs'] / r['funcs'] for r in rs); mp = st.mean(r['mutating_funcs'] / r['funcs'] for r in rs)
        print(f"{g:9} {len(rs):2} {m('funcs'):5.0f} {iop*100:4.0f} {mp*100:5.0f} {m('dc'):11.1f} {m('frozen_dc'):6.1f} {m('enums'):5.1f} {m('result_types'):12.1f} {m('raises'):6.1f} {m('hof'):4.1f} {m('lambdas'):7.1f}")

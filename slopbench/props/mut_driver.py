"""Single-site mutation probe: how many source sites own a cross-cutting rule?

For a rule keyword (e.g. the error category 'parse_error'), every occurrence of
that exact string literal in the program is mutated on its own. After each
mutation the matching cross-route property is re-run on every command route.
  - all routes change  -> this one site owns the rule for the whole program
  - some routes change -> the rule has more than one owner
  - no route changes   -> the site does not decide this rule
Black-box behaviour decides the outcome; the program is only edited in a
throwaway copy inside the container.
"""
import argparse, ast, glob, json, os, random, sys
sys.path.insert(0, os.path.dirname(__file__))
import prop_driver as pd

def literal_sites(path, target):
    src = open(path).read()
    try: tree = ast.parse(src)
    except SyntaxError: return src, []
    inside_f = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            for c in ast.walk(n): inside_f.add(id(c))
    sites = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == target and id(n) not in inside_f
             and n.lineno == n.end_lineno]
    return src, sorted(sites, key=lambda n: (n.lineno, n.col_offset))

def mutate(src, node, target):
    lines = src.split('\n'); ln = lines[node.lineno - 1]
    b = ln.encode(); new = b[:node.col_offset] + repr(target + '_MUT').encode() + b[node.end_col_offset:]
    lines[node.lineno - 1] = new.decode()
    return '\n'.join(lines)

def check(entry, ckpt, rule, rng_seed):
    """Return {route: bool} for the property tied to this rule."""
    rng = random.Random(rng_seed); random.seed(rng_seed)
    valid, malformed, outside, words, scopes_bad = pd.gen_inputs(rng, 2)
    out = {}
    for name, cmd, stdin in pd.routes(ckpt):
        if rule == 'revision':
            rc, o = pd.call(entry, [], cmd, stdin); ok = isinstance(o, dict) and o.get('revision') == '1.0'
        elif rule == 'latest':
            rc, o = pd.call(entry, ['--revision', 'latest'], cmd, stdin); ok = isinstance(o, dict) and o.get('revision') == '1.2'
        elif rule == 'parse_error':
            ok = True
            for raw in malformed:
                rc, o = pd.call(entry, ['--revision', raw], cmd, stdin)
                ok &= rc == 1 and isinstance(o, dict) and o.get('error') == 'parse_error'
        elif rule == 'unsupported_revision':
            ok = True
            for raw in outside[:2]:
                rc, o = pd.call(entry, ['--revision', raw], cmd, stdin)
                ok &= rc == 1 and isinstance(o, dict) and o.get('error') == 'unsupported_revision'
        out[name] = bool(ok)
    return out

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--ckpt', type=int, default=8); a = ap.parse_args()
    files = [f for f in glob.glob('**/*.py', recursive=True) if '.venv' not in f and not os.path.basename(f).startswith('test_')]
    report = {}
    for rule in ('parse_error', 'unsupported_revision', 'latest', 'revision'):
        base = check('forge.py', a.ckpt, rule, 7)
        routes_n = len(base); res = []
        for f in files:
            src, sites = literal_sites(f, rule)
            for node in sites:
                open(f, 'w').write(mutate(src, node, rule))
                try: after = check('forge.py', a.ckpt, rule, 7)
                finally: open(f, 'w').write(src)
                changed = sum(1 for r in base if base[r] and not after[r])
                res.append(dict(file=f, line=node.lineno, routes_changed=changed))
        eff = [r for r in res if r['routes_changed'] > 0]
        report[rule] = dict(routes=routes_n, baseline_ok=sum(base.values()), literal_sites=len(res),
                            effective_sites=len(eff), max_routes_changed=max([r['routes_changed'] for r in res], default=0),
                            single_owner=any(r['routes_changed'] == sum(base.values()) for r in res), sites=res)
    print(json.dumps(report))

if __name__ == '__main__':
    main()

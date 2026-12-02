"""Cross-route property tests for forge (black box).

Each property is one rule that the specification states for *every* command
(checkpoint 7: revision negotiation; checkpoint 8: scope/role flags). We check
the rule separately on every command route and record, per route, whether it
held on all generated inputs. A rule that holds on some routes and fails on
others means the routes do not share one implementation of that rule.

Runs inside a container; only talks to the program through its CLI.
"""
import argparse, json, random, subprocess, sys, tempfile, uuid

def routes(ckpt):
    U = str(uuid.UUID(int=random.getrandbits(128), version=4))
    bad = '{not json'
    r = [
        ('blueprint list', ['blueprint', 'list'], None), ('allocation list', ['allocation', 'list'], None),
        ('unit list', ['unit', 'list'], None), ('module list', ['module', 'list'], None),
        ('tag list', ['tag', 'list'], None), ('ledger capabilities', ['ledger', 'capabilities'], None),
        ('blueprint get', ['blueprint', 'get', U], None), ('allocation get', ['allocation', 'get', U], None),
        ('unit get', ['unit', 'get', U], None), ('module get', ['module', 'get', U], None),
        ('tag get', ['tag', 'get', U], None),
        ('blueprint delete', ['blueprint', 'delete', U], None), ('allocation delete', ['allocation', 'delete', U], None),
        ('tag delete', ['tag', 'delete', U], None),
        ('blueprint create', ['blueprint', 'create'], bad), ('allocation create', ['allocation', 'create'], bad),
        ('unit create', ['unit', 'create'], bad), ('module create', ['module', 'create'], bad),
        ('tag create', ['tag', 'create'], bad), ('allocation bind', ['allocation', 'bind'], bad),
        ('unit activate', ['unit', 'activate', U], None), ('unit deactivate', ['unit', 'deactivate', U], None),
    ]
    if ckpt >= 8:
        r += [('schema version', ['schema', 'version'], None), ('check readiness', ['check', 'readiness'], None)]
    return r

def call(entry, glob, cmd, stdin):
    with tempfile.TemporaryDirectory() as d:
        try:
            p = subprocess.run([sys.executable, entry, '--data-dir', d, *glob, *cmd], input=stdin or '',
                               capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            return None, None
    try: out = json.loads(p.stdout)
    except Exception: out = None
    return p.returncode, out

def shape(rc, out):
    """Comparable summary of a response: exit code, error category, key set."""
    if not isinstance(out, dict): return (rc, 'non-object')
    return (rc, out.get('error'), tuple(sorted(k for k in out if k != 'detail')))

def gen_inputs(rng, n):
    zeros = lambda: '0' * rng.randint(0, 3)
    valid = [(f"{zeros()}1.{zeros()}{m}", f"1.{m}") for m in (rng.randint(0, 2) for _ in range(n))]
    malformed = rng.sample(['abc', '1', '1.', '.1', '-1.0', '1.-1', '1.x', '1.2.3', 'v1.0', '1,0', '1.0 ', 'one.two',
                            '1..2', '+1.0', '1.0a', 'latest1'], n)
    outside = rng.sample(['2.0', '1.3', '0.9', '1.10', '0.0', '10.0', '1.99', '3.1'], min(n, 8))
    words = ['admin', 'owner', 'viewer', 'ops', 'svc-' + str(rng.randint(1, 999)), 'x' * rng.randint(1, 12)]
    scopes_bad = rng.sample(['global', 'tenant', 'SYSTEM', 'Project', 'proj', 'sys', 'all', 'project ', 'none', ''], n)
    return valid, malformed, outside, words, scopes_bad

def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--entry'); ap.add_argument('--ckpt', type=int)
    ap.add_argument('--seed', type=int, default=20261201); ap.add_argument('--n', type=int, default=5)
    a = ap.parse_args()
    random.seed(a.seed); rng = random.Random(a.seed)
    valid, malformed, outside, words, scopes_bad = gen_inputs(rng, a.n)
    res = {}
    def rec(prop, route, ok): res.setdefault(prop, {}).setdefault(route, []).append(bool(ok))
    for name, cmd, stdin in routes(a.ckpt):
        base_rc, base = call(a.entry, [], cmd, stdin)
        # P1 every non-version response carries the negotiated revision (default 1.0)
        rec('P1_revision_field_default', name, isinstance(base, dict) and base.get('revision') == '1.0')
        # P2 `latest` resolves to 1.2 on every command
        rc, out = call(a.entry, ['--revision', 'latest'], cmd, stdin)
        rec('P2_revision_latest', name, isinstance(out, dict) and out.get('revision') == '1.2')
        # P3 leading zeros are normalised on every command
        for raw, canon in valid:
            rc, out = call(a.entry, ['--revision', raw], cmd, stdin)
            rec('P3_revision_normalised', name, isinstance(out, dict) and out.get('revision') == canon)
        # P4 malformed revision -> parse_error, exit 1, on every command
        for raw in malformed:
            rc, out = call(a.entry, ['--revision', raw], cmd, stdin)
            rec('P4_revision_parse_error', name, rc == 1 and isinstance(out, dict) and out.get('error') == 'parse_error')
        # P5 out-of-range revision -> unsupported_revision on every command
        for raw in outside:
            rc, out = call(a.entry, ['--revision', raw], cmd, stdin)
            rec('P5_revision_unsupported', name, rc == 1 and isinstance(out, dict) and out.get('error') == 'unsupported_revision')
        # P6 errors are exit 1 with error+detail; successes are exit 0 (uniform error contract)
        if isinstance(base, dict) and 'error' in base:
            rec('P6_error_contract', name, base_rc == 1 and 'detail' in base)
        else:
            rec('P6_error_contract', name, base_rc == 0 or name == 'check readiness')
        if a.ckpt >= 8:
            # P7 unrecognised --scope -> validation_error on any command
            for s in scopes_bad:
                rc, out = call(a.entry, ['--scope', s], cmd, stdin)
                rec('P7_scope_invalid', name, rc == 1 and isinstance(out, dict) and out.get('error') == 'validation_error')
            # P8 --role and --scope project are accepted on all commands and do not change
            #    the response of operations that are not protected
            if name not in ('blueprint create', 'blueprint delete'):
                for w in words[:a.n]:
                    rc, out = call(a.entry, ['--role', w, '--scope', 'project'], cmd, stdin)
                    rec('P8_role_scope_accepted', name, shape(rc, out) == shape(base_rc, base))
    print(json.dumps({p: {r: all(v) for r, v in rs.items()} for p, rs in res.items()}))

if __name__ == '__main__':
    main()

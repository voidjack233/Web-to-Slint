"""Build and execute source and real Vite bundle output in a temporary Cargo host."""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web_to_slint import compile_bundle
from web_to_slint.bundle import compile_ir_bundle

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "rust_backend"
sys.path.insert(0, str(FIXTURE))
from capability_fixture import make_capability_ir
from numeric_capability_fixture import make_numeric_capability_ir
from numeric_fixture import make_numeric_ir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vite-node-modules", type=Path, required=True,
                        help="Existing node_modules with Vite, react, and react-dom")
    parser.add_argument("--offline", action="store_true", help="Use cached Cargo dependencies")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        shutil.copytree(FIXTURE, work, dirs_exist_ok=True)
        (work / "node_modules").symlink_to(args.vite_node_modules.resolve(), target_is_directory=True)
        host = work / "host"
        collection_ops = work / "collection_ops"
        reducer = work / "reducer"
        semantics = work / "semantics"
        frontend_numeric = work / "frontend_numeric"
        float_collections = work / "float_collections"
        numeric_integration = work / "numeric_integration"
        env_apis = work / "env_apis"
        app_integration = work / "app_integration"
        for sub in (collection_ops, reducer, semantics, frontend_numeric, float_collections, numeric_integration, env_apis, app_integration):
            for file in ("main.tsx", "index.html"):
                shutil.copyfile(work / file, sub / file)
        for prefix, fixture in (
            ("", work), ("ops_", collection_ops), ("reducer_", reducer), ("sem_", semantics),
            ("num_frontend_", frontend_numeric), ("float_collections_", float_collections),
            ("num_integration_", numeric_integration), ("env_apis_", env_apis), ("app_integration_", app_integration),
        ):
            subprocess.run(
                [work / "node_modules/.bin/vite", "build", "--configLoader", "native",
                 "--config", work / "vite.config.mjs"],
                cwd=fixture, check=True,
            )
            for name, path in (("source", "App.tsx"), ("bundle", "dist/index.html")):
                bundle = compile_bundle(fixture / path, output_dir=host / (prefix + name))
                if prefix == "app_integration_":
                    assert len(bundle.plan.ui_fields) == 1
                    assert all(bundle.plan.state_owners[state] == "slint" for state in bundle.plan.ui_fields)
                bundle.write()
                # Inline test modules resolve relative Rust paths from these directories.
                (host / "tests" / (prefix + name)).mkdir()
            oracle_env = None
            if prefix == "env_apis_":
                import os
                oracle_env = {**os.environ, "TZ": "America/New_York"}
            oracle = subprocess.check_output(["node", fixture / "oracle.mjs"], text=True, env=oracle_env)
            (host / "tests" / (prefix + "oracle.txt")).write_text(oracle, encoding="utf-8")
        compile_ir_bundle(make_capability_ir(), output_dir=host / "cap_env").write()
        (host / "tests" / "cap_env").mkdir()
        compile_ir_bundle(make_numeric_ir(), output_dir=host / "num_backend").write()
        (host / "tests" / "num_backend").mkdir()
        compile_ir_bundle(make_numeric_capability_ir(), output_dir=host / "num_cap", frontend_numeric=True).write()
        (host / "tests" / "num_cap").mkdir()
        num_oracle = subprocess.check_output(["node", "-e", """
const vals = [
  [0, "0"], [-0, "-0"], [NaN, "NaN"], [Infinity, "Infinity"], [-Infinity, "-Infinity"],
  [1, "1"], [-1, "-1"], [0.1, "0.1"], [0.2, "0.2"], [0.1 + 0.2, "0.1+0.2"],
  [0.5, "0.5"], [-0.5, "-0.5"], [1.5, "1.5"], [-1.5, "-1.5"],
  [1e-5, "1e-5"], [1e-6, "1e-6"], [9.999999999999997e-7, "below-1e-6"],
  [1e-7, "1e-7"], [1.23e-7, "1.23e-7"], [5e-324, "5e-324"],
  [1e20, "1e20"], [9.999999999999999e20, "below-1e21"],
  [1e21, "1e21"], [1.5e21, "1.5e21"],
  [Number.MAX_SAFE_INTEGER, "max_safe"], [Number.MIN_SAFE_INTEGER, "min_safe"],
  [Number.MAX_VALUE, "max_val"], [1700000000000, "ts"]
];
for (const [v, label] of vals) {
  console.log(label + "\\t" + String(v));
}
"""], text=True)
        (host / "tests" / "num_float_oracle.txt").write_text(num_oracle, encoding="utf-8")
        num_10k_oracle = subprocess.check_output(["node", "-e", """
let state = 0x123456789abcdef0n;
const MASK = (1n << 64n) - 1n;
function nextU64() {
  state = (state + 0x9E3779B97F4A7C15n) & MASK;
  let z = state;
  z = ((z ^ (z >> 30n)) * 0xBF58476D1CE4E5B9n) & MASK;
  z = ((z ^ (z >> 27n)) * 0x94D049BB133111EBn) & MASK;
  return (z ^ (z >> 31n)) & MASK;
}
const buf = new ArrayBuffer(8);
const u64 = new BigUint64Array(buf);
const f64 = new Float64Array(buf);
function toHex(x) {
  if (Number.isNaN(x)) return "7ff8000000000000";
  f64[0] = x;
  return u64[0].toString(16).padStart(16, "0");
}
const seedBits = [
  0x0000000000000000n, 0x8000000000000000n, 0x7ff8000000000000n,
  0x7ff8000000000001n, 0xfff8000000000001n,
  0x7ff0000000000000n, 0xfff0000000000000n,
  0x0010000000000000n, 0x7fefffffffffffffn, 0xffefffffffffffffn,
  1n, 0x8000000000000001n,
  0x3fe0000000000000n, 0xbfe0000000000000n, 0x3ff8000000000000n, 0xbff8000000000000n,
  0x3fdfffffffffffffn, 0xbfe0000000000001n,
  0x3eb0c6f7a0b5ed8dn, 0x3eb0c6f7a0b5ed8cn, 0x3eb0c6f7a0b5ed8en,
  0x444b1ae4d6e2ef50n, 0x444b1ae4d6e2ef4fn, 0x444b1ae4d6e2ef51n,
  0x432ffffffffffffen, 0x4330000000000000n, 0x4330000000000001n,
  0x433fffffffffffffn, 0xc33fffffffffffffn,
];
const bits = [...seedBits];
while (bits.length < 10000) {
  const r = nextU64();
  const m = bits.length % 5;
  let b;
  if (m === 0) {
    b = r;
  } else if (m === 1) {
    const sign = (r & 1n) << 63n;
    const exp = (995n + ((r >> 1n) % 105n)) << 52n;
    const mant = (r >> 12n) & ((1n << 52n) - 1n);
    b = sign | exp | mant;
  } else if (m === 2) {
    const sign = (r & 1n) << 63n;
    const exp = (1020n + ((r >> 1n) % 58n)) << 52n;
    const mant = (r >> 12n) & ((1n << 52n) - 1n);
    b = sign | exp | mant;
  } else if (m === 3) {
    const sign = (r & 1n) << 63n;
    const exp = ((r >> 1n) % 3n) << 52n;
    const mant = (r >> 12n) & ((1n << 52n) - 1n);
    b = sign | exp | mant;
  } else {
    const base = (r & 1n) === 0n ? 0x3eb0c6f7a0b5ed8dn : 0x444b1ae4d6e2ef50n;
    const delta = ((r >> 1n) % 200n) - 100n;
    b = ((base + delta) & MASK) | ((r & 2n) << 62n);
  }
  bits.push(b);
}
const xs = bits.map(b => { u64[0] = b; return f64[0]; });
for (let i = 0; i < bits.length; i++) {
  const x = xs[i], y = xs[(i + 1) % xs.length];
  console.log([
    bits[i].toString(16).padStart(16, "0"),
    String(x),
    toHex(Math.round(x)),
    toHex(Math.sign(x)),
    toHex(Math.min(x, y)),
    toHex(Math.max(x, y)),
    toHex(x % y),
    toHex(Math.pow(x, y)),
  ].join("|"));
}
"""], text=True)
        (host / "tests" / "num_10k_oracle.txt").write_text(num_10k_oracle, encoding="utf-8")
        subprocess.run(
            ["cargo", "test", *(["--offline"] if args.offline else []), "--", "--test-threads=1"],
            cwd=host, check=True,
        )


if __name__ == "__main__":
    main()

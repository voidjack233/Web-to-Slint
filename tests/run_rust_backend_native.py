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
        for sub in (collection_ops, reducer, semantics):
            for file in ("main.tsx", "index.html"):
                shutil.copyfile(work / file, sub / file)
        for prefix, fixture in (("", work), ("ops_", collection_ops), ("reducer_", reducer), ("sem_", semantics)):
            subprocess.run(
                [work / "node_modules/.bin/vite", "build", "--configLoader", "native",
                 "--config", work / "vite.config.mjs"],
                cwd=fixture, check=True,
            )
            for name, path in (("source", "App.tsx"), ("bundle", "dist/index.html")):
                compile_bundle(fixture / path, output_dir=host / (prefix + name)).write()
                # Inline test modules resolve relative Rust paths from these directories.
                (host / "tests" / (prefix + name)).mkdir()
            oracle = subprocess.check_output(["node", fixture / "oracle.mjs"], text=True)
            (host / "tests" / (prefix + "oracle.txt")).write_text(oracle, encoding="utf-8")
        compile_ir_bundle(make_capability_ir(), output_dir=host / "cap_env").write()
        (host / "tests" / "cap_env").mkdir()
        subprocess.run(
            ["cargo", "test", *(["--offline"] if args.offline else []), "--", "--test-threads=1"],
            cwd=host, check=True,
        )


if __name__ == "__main__":
    main()

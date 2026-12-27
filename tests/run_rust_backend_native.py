"""Build and execute source and real Vite bundle output in a temporary Cargo host."""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web_to_slint import compile_bundle

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "rust_backend"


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
        subprocess.run([work / "node_modules/.bin/vite", "build", "--configLoader", "native"], cwd=work, check=True)
        host = work / "host"
        for name, path in (("source", "App.tsx"), ("bundle", "dist/index.html")):
            compile_bundle(work / path, output_dir=host / name).write()
        oracle = subprocess.check_output(["node", work / "oracle.mjs"], text=True)
        (host / "tests" / "oracle.txt").write_text(oracle, encoding="utf-8")
        # Path attributes inside inline Rust test modules resolve from the corresponding directory.
        for module in ("source", "bundle"):
            (host / "tests" / module).mkdir()
        subprocess.run(
            ["cargo", "test", *(["--offline"] if args.offline else []), "--", "--test-threads=1"],
            cwd=host, check=True,
        )


if __name__ == "__main__":
    main()

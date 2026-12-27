import argparse
from pathlib import Path
from . import UNSET, WindowConstraints, compile_bundle, translate
from .target_allocation import TargetError


def _parse_dim_arg(raw: str) -> str | None:
    if raw.strip().lower() in ("none", "off", "unrestricted"):
        return None
    return raw.strip()


def main():
    parser = argparse.ArgumentParser(
        prog="python3 -m web_to_slint.cli",
        description="Compile web UI to Slint, with Rust application logic in the slint-rust target.",
    )
    parser.add_argument("input", type=Path, help="Input HTML file")
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Output .slint file (defaults to input with .slint suffix)",
    )
    parser.add_argument("--target", choices=("slint", "slint-rust"), default="slint",
                        help="Output standalone Slint or a coordinated Slint and Rust bundle")
    parser.add_argument("--out-dir", type=Path, help="Fresh output directory for --target slint-rust")
    parser.add_argument(
        "--min-width",
        type=_parse_dim_arg,
        default=UNSET,
        help="Override Window min-width (e.g. 320px, 400, or 'none' to disable)",
    )
    parser.add_argument(
        "--min-height",
        type=_parse_dim_arg,
        default=UNSET,
        help="Override Window min-height (e.g. 240px, 300, or 'none' to disable)",
    )
    parser.add_argument(
        "--max-width",
        type=_parse_dim_arg,
        default=UNSET,
        help="Override Window max-width (e.g. 1600px, or 'none' to disable)",
    )
    parser.add_argument(
        "--max-height",
        type=_parse_dim_arg,
        default=UNSET,
        help="Override Window max-height (e.g. 1000px, or 'none' to disable)",
    )
    parser.add_argument(
        "--preferred-width",
        type=_parse_dim_arg,
        default=UNSET,
        help="Override initial Window preferred-width (e.g. 1280px, or 'none' to omit)",
    )
    parser.add_argument(
        "--preferred-height",
        type=_parse_dim_arg,
        default=UNSET,
        help="Override initial Window preferred-height (e.g. 800px, or 'none' to omit)",
    )
    parser.add_argument(
        "--no-default-window-constraints",
        action="store_true",
        help="Disable default 320x240 minimum window size while keeping CSS <body> constraints",
    )
    parser.add_argument(
        "--no-window-constraints",
        action="store_true",
        help="Disable both default and CSS <body> window min/max constraints",
    )
    parser.add_argument(
        "--enable-js",
        action="store_true",
        help="Opt in to translating vanilla JavaScript (<script> and local ES modules) into reactive IR",
    )
    parser.add_argument(
        "--enable-react",
        action="store_true",
        help="Opt in to translating React JSX/TSX source or React production bundles into reactive IR",
    )
    parser.add_argument(
        "--css",
        dest="extra_css",
        action="append",
        type=Path,
        default=None,
        help="Additional compiled stylesheet path (repeatable; overrides Tailwind auto-discovery)",
    )
    parser.add_argument(
        "--base-url",
        dest="base_url",
        type=str,
        default=None,
        help="Override Vite base URL prefix for root-relative asset resolution (e.g. /my-app/)",
    )
    parser.add_argument(
        "--no-hover",
        dest="assume_hover",
        action="store_false",
        default=True,
        help="Treat @media (hover: hover) as false instead of assuming a desktop hover target",
    )
    args = parser.parse_args()

    html_path: Path = args.input
    output_path: Path = args.output if args.output is not None else html_path.with_suffix(".slint")

    if args.no_window_constraints:
        wc = WindowConstraints.unconstrained()
    else:
        wc = WindowConstraints(
            min_width=args.min_width,
            min_height=args.min_height,
            max_width=args.max_width,
            max_height=args.max_height,
            preferred_width=args.preferred_width,
            preferred_height=args.preferred_height,
            use_defaults=not args.no_default_window_constraints,
        )

    if args.target == "slint-rust":
        if args.output is not None or args.out_dir is None or args.enable_js:
            parser.error("--target slint-rust requires --out-dir and a React input, with no positional output or --enable-js")
        try:
            bundle = compile_bundle(
                html_path, output_dir=args.out_dir, window_constraints=wc,
                extra_css=args.extra_css, base_url=args.base_url, assume_hover=args.assume_hover,
            )
            bundle.write()
        except (OSError, TargetError) as exc:
            parser.exit(1, f"{exc}\n")
        for diagnostic in bundle.diagnostics:
            print(f"{diagnostic.level.capitalize()}: {diagnostic.message}")
        print(f"Translated {html_path.name} -> {bundle.output_dir}")
        return
    if args.out_dir is not None:
        parser.error("--out-dir requires --target slint-rust")
    translate(
        html_path,
        output_path,
        window_constraints=wc,
        enable_js=args.enable_js,
        enable_react=args.enable_react,
        extra_css=args.extra_css,
        base_url=args.base_url,
        assume_hover=args.assume_hover,
    )
    print(f"Translated {html_path.name} -> {output_path}")


if __name__ == "__main__":
    main()

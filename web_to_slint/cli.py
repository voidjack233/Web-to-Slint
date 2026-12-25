import argparse
from pathlib import Path
from . import UNSET, WindowConstraints, translate


def _parse_dim_arg(raw: str) -> str | None:
    if raw.strip().lower() in ("none", "off", "unrestricted"):
        return None
    return raw.strip()


def main():
    parser = argparse.ArgumentParser(
        prog="python3 -m web_to_slint.cli",
        description="Translate HTML/CSS into standalone Slint code.",
    )
    parser.add_argument("input", type=Path, help="Input HTML file")
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Output .slint file (defaults to input with .slint suffix)",
    )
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
            use_defaults=not args.no_default_window_constraints,
        )

    translate(
        html_path,
        output_path,
        window_constraints=wc,
        enable_js=args.enable_js,
        enable_react=args.enable_react,
    )
    print(f"Translated {html_path.name} -> {output_path}")


if __name__ == "__main__":
    main()

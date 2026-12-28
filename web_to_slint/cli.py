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
        description="Compile web UI to standalone Slint.",
    )
    parser.add_argument("input", type=Path, help="Input HTML file or React JSX/TSX entry")
    parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help="Output .slint file (defaults to input with .slint suffix)",
    )
    parser.add_argument("--target", choices=("slint",), default="slint",
                        help="Output target (standalone Slint)")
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
    parser.add_argument(
        "--extract-interface",
        dest="extract_interface",
        action="store_true",
        default=False,
        help="Extract typed external inputs and action callbacks on the root Slint component (opt-in)",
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

    translate(
        html_path,
        output_path,
        window_constraints=wc,
        enable_js=args.enable_js,
        enable_react=args.enable_react,
        extra_css=args.extra_css,
        base_url=args.base_url,
        assume_hover=args.assume_hover,
        extract_interface=args.extract_interface,
    )
    print(f"Translated {html_path.name} -> {output_path}")


if __name__ == "__main__":
    main()

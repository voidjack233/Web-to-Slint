import sys
from pathlib import Path
from . import translate


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 -m web_to_slint.cli <input.html> [output.slint]")
        sys.exit(1)

    html_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2]) if len(sys.argv) >= 3 else html_path.with_suffix(".slint")

    translate(html_path, output_path)
    print(f"Translated {html_path.name} -> {output_path}")


if __name__ == "__main__":
    main()

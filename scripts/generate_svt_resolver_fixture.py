"""Generate a local, unpublished SVT resolver M3U fixture (explicit opt-in)."""
import argparse
from pathlib import Path

from teclosync.svt_resolver import render_svt_m3u


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enable-svt-resolver-generation", action="store_true",
                        help="required explicit opt-in; fixture is never published")
    parser.add_argument("--output", required=True, help="local fixture output path")
    args = parser.parse_args()
    if not args.enable_svt_resolver_generation:
        parser.error("generation is disabled; pass --enable-svt-resolver-generation")
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_svt_m3u(), encoding="utf-8", newline="\n")
    print(f"wrote unpublished SVT resolver fixture: {target}")


if __name__ == "__main__":
    main()

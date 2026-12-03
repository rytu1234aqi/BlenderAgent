"""Build an installable Blender Bridge zip from the single source directory."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path to a new .zip file")
    parser.add_argument("--legacy", action="store_true", help="Package for Install Legacy Add-on")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".zip":
        parser.error("output must end in .zip")
    source = Path(__file__).resolve().parents[1] / "blender_bridge"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with ZipFile(args.output, "x", compression=ZIP_DEFLATED) as archive:
            if args.legacy:
                archive.write(source / "__init__.py", "blender_bridge/__init__.py")
            else:
                for name in ("__init__.py", "blender_manifest.toml"):
                    archive.write(source / name, name)
    except FileExistsError:
        parser.error(f"output already exists: {args.output}")
    print(args.output.resolve())


if __name__ == "__main__":
    main()

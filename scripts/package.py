"""Build a distributable ZIP without environments, caches or secrets."""

import zipfile
from pathlib import Path

EXCLUDED = {".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "dist", "tmp", ".git"}


def main():
    root = Path(__file__).resolve().parents[1]
    destination = root / "dist" / "ivp-indexer.zip"
    destination.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if not path.is_file() or any(
                part in EXCLUDED or part.endswith(".egg-info") for part in relative.parts
            ):
                continue
            if path.name in {".env", ".coverage"} or (
                "secrets" in relative.parts and path.name != ".gitkeep"
            ):
                continue
            archive.write(path, Path("ivp") / relative)
    print(destination)


if __name__ == "__main__":
    main()

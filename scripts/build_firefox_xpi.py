"""Builds cross-browser Firefox .xpi package for Browser Bridge from chrome_extension/."""
from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXT_SRC = ROOT / "chrome_extension"
OUT_DIR = ROOT / "extensions"
XPI_NAME = "browser-bridge@zero-copy-agent.local.xpi"


def build_firefox_xpi(out_path: Path | None = None) -> Path:
    dest = out_path or (OUT_DIR / XPI_NAME)
    dest.parent.mkdir(parents=True, exist_ok=True)
    firefox_manifest = EXT_SRC / "manifest.firefox.json"
    if not firefox_manifest.is_file():
        raise FileNotFoundError(f"Missing {firefox_manifest}")

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(firefox_manifest, arcname="manifest.json")
        for file_path in sorted(EXT_SRC.rglob("*")):
            if not file_path.is_file():
                continue
            if file_path.name in ("manifest.json", "manifest.firefox.json"):
                continue
            zf.write(file_path, arcname=file_path.relative_to(EXT_SRC).as_posix())
    return dest


if __name__ == "__main__":
    built = build_firefox_xpi()
    print(f"Built Firefox XPI: {built}")

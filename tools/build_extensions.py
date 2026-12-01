"""Package the Chrome and Zephium variants for an existing PaintWatch installation."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--app-dir",
        type=Path,
        help="also install both unpacked extensions beside the executable",
    )
    app_dir = parser.parse_args().app_dir
    root = Path(__file__).resolve().parents[1]
    extension = root / "extension"
    manifest = json.loads((extension / "manifest.json").read_text(encoding="utf-8"))
    chrome = manifest.copy()
    # Unpacked Chrome installations keep their path-derived ID. Zephium needs a key.
    del chrome["key"]
    manifest["permissions"] = [*manifest["permissions"], "tabs"]
    manifest["content_scripts"] = [
        *manifest["content_scripts"],
        {
            "matches": ["http://127.0.0.1/zephium-tab"],
            "js": ["stage.js"],
            "run_at": "document_end",
        },
    ]
    manifest["web_accessible_resources"] = [
        {"resources": ["close.html"], "matches": manifest["host_permissions"]}
    ]
    archive = (
        root / "downloads" / f"PaintWatch-Chrome-Zephium-{manifest['version']}.zip"
    )
    with ZipFile(archive, "w") as bundle:
        for browser, settings in (("Chrome", chrome), ("Zephium", manifest)):
            for path in sorted(extension.iterdir()):
                if path.is_file():
                    data = path.read_bytes()
                    if path.name == "manifest.json":
                        data = (
                            json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
                        ).encode()
                    if app_dir:
                        folder = app_dir / (
                            "extension" if browser == "Chrome" else "extension-Zephium"
                        )
                        folder.mkdir(parents=True, exist_ok=True)
                        (folder / path.name).write_bytes(data)
                    info = ZipInfo(f"{browser}/{path.name}")
                    info.compress_type = ZIP_DEFLATED
                    bundle.writestr(info, data)
    print(archive)


if __name__ == "__main__":
    main()

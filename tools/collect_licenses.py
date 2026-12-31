"""Collect notices from a dedicated Windows build environment."""
from importlib import metadata
from pathlib import Path
import shutil
import sys


def collect(out, python_home, packages):
    shutil.copyfile(Path(__file__).resolve().parents[1] / "LICENSE", out / "LICENSE")
    root = out / "licenses"
    root.mkdir()
    missing = []
    lines = [
        "Hitomede: see LICENSE. Third-party components retain their own licenses.",
        "This application uses Qt and PySide6 under the GNU LGPL version 3.",
        "You may replace LGPL libraries with compatible modified versions and",
        "reverse engineer the application to debug such modifications.",
        "See licenses/ for notices and the accompanying source distribution.",
        "",
        "Build environment (includes build-only packages):",
    ]

    def copy(label, directory, entries):
        count = 0
        for src, relative in entries:
            dest = root / directory / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            count += 1
        if not count:
            missing.append(label)
        lines.append(f"{label}: {count} files")

    python_license = python_home / "LICENSE.txt"
    copy("Python " + sys.version.split()[0], "Python",
         [(python_license, python_license.name)] if python_license.is_file() else [])
    for dist in sorted(packages, key=lambda d: d.name.lower()):
        entries = []
        for file in dist.files or ():
            if file.is_absolute() or ".." in file.parts or len(file.parts) < 2:
                continue
            if not file.parts[0].endswith(".dist-info"):
                continue
            if file.parts[1].lower() == "licenses" or file.name.lower().startswith(
                ("license", "licence", "copying", "notice", "copyright", "authors")
            ):
                entries.append((dist.locate_file(file), Path(*file.parts[1:])))
        copy(f"{dist.name} {dist.version}", dist.name, entries)

    (out / "THIRD_PARTY_NOTICES.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if missing:
        print("Check missing license files: " + ", ".join(missing), file=sys.stderr)


if __name__ == "__main__":
    collect(Path(sys.argv[1]), Path(sys.base_prefix), metadata.distributions())

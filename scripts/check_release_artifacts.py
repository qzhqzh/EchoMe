"""Check the exact public package payload before uploading release artifacts."""

import argparse
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def expected_payload(root: Path) -> dict[str, bytes]:
    paths = (
        subprocess.check_output(["git", "ls-files", "-z", "--", "echome", "echome_mcp"], cwd=root)
        .decode()
        .split("\0")
    )
    return {
        name: (root / name).read_bytes()
        for name in paths
        if name.endswith(".py") or name == "echome/seed_memories.json"
    }


def check_payload(
    names: list[str], content: dict[str, bytes], expected: dict[str, bytes], metadata: set[str]
) -> None:
    if len(names) != len(set(names)) or set(names) != set(expected) | metadata:
        # Do not print potentially sensitive file names to public CI logs.
        raise ValueError("Unexpected, missing or duplicate files in the distribution")
    if any(content.get(name) != data for name, data in expected.items()):
        raise ValueError("Distribution contents differ from the reviewed sources")


def verify(directory: Path, root: Path = ROOT) -> None:
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    prefix = f"echome-{version}"
    wheel = directory / f"{prefix}-py3-none-any.whl"
    source = directory / f"{prefix}.tar.gz"
    if {p for p in directory.iterdir() if p.name != ".gitignore"} != {wheel, source}:
        raise ValueError("Expected one wheel and one source distribution")
    payload = expected_payload(root)
    info = {
        f"{prefix}.dist-info/{name}"
        for name in ("METADATA", "WHEEL", "entry_points.txt", "licenses/LICENSE", "RECORD")
    }
    with zipfile.ZipFile(wheel) as archive:
        files = archive.namelist()
        check_payload(files, {n: archive.read(n) for n in files if n in payload}, payload, info)

    sources = payload | {
        n: (root / n).read_bytes() for n in ("LICENSE", "README.md", "pyproject.toml")
    }
    with tarfile.open(source, "r:gz") as tar:
        names: list[str] = []
        content: dict[str, bytes] = {}
        for entry in tar:
            if not entry.isfile() or not entry.name.startswith(f"{prefix}/"):
                raise ValueError("Unexpected source distribution entry")
            name = entry.name.removeprefix(f"{prefix}/")
            names.append(name)
            if name == ".gitignore":
                sources[name] = (root / name).read_bytes()
            if name in sources:
                stream = tar.extractfile(entry)
                if stream is None:
                    raise ValueError("Unreadable source distribution entry")
                content[name] = stream.read()
        check_payload(names, content, sources, {"PKG-INFO"})
    print(f"Verified {prefix} wheel and sdist against {len(payload)} tracked runtime files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?", default=ROOT / "dist")
    verify(parser.parse_args().directory)

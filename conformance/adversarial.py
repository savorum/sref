#!/usr/bin/env python3
"""Hostile conformance cases generated at runtime.

The committed corpus proves particular published error categories with small,
readable fixtures. These cases are hostile shapes that are better generated
than committed: archive path and entry-type attacks, colliding names,
pathological JSON, expansion bombs, corrupted archive metadata, and seeded
byte fuzz.

`runner.py --adversarial` adds them to a run, so any implementation can be
driven through them with its adapter. A resource limit is an implementation
policy (section 4), so a case whose outcome depends on a limit's value expects
only a refusal in a normative category, or, for a bomb, any normative answer
within the runner's timeout.

`cases(directory)` writes the fixtures into `directory` and returns manifest
entries that point at them.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import pathlib
import random
import stat
import zipfile
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXED_TIME = (1980, 1, 1, 0, 0, 0)

#: Expanded size of each bomb. Deflate cannot exceed roughly 1032:1, so this
#: compresses to about 128 KiB.
BOMB_BYTES = 128 * 1024 * 1024

FUZZ_SEED = 0x53524546
FUZZ_CASES = 24
MUTATION_CASES = 32


def compact(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def entry(
    name: str,
    data: bytes,
    *,
    mode: int = stat.S_IFREG | 0o644,
    compression: int = zipfile.ZIP_STORED,
) -> tuple[zipfile.ZipInfo, bytes]:
    info = zipfile.ZipInfo(name, FIXED_TIME)
    info.create_system = 3
    info.external_attr = mode << 16
    info.compress_type = compression
    return info, data


def archive(entries: list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as destination:
        for info, data in entries:
            destination.writestr(info, data)
    return output.getvalue()


def minimal_recipe() -> dict[str, Any]:
    return json.loads((ROOT / "tests/valid/minimal.recipe.json").read_text(encoding="utf-8"))


def package(
    recipe: dict[str, Any] | None = None,
    assets: list[tuple[str, str, bytes]] | None = None,
    *,
    paths: dict[str, str] | None = None,
    modes: dict[str, int] | None = None,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    """A package whose manifest and recipe agree on every asset.

    `paths` overrides an asset's archive path by asset ID, and `modes` its
    Unix entry type, so a single defect can be placed in an otherwise valid
    package.
    """
    document = copy.deepcopy(recipe or minimal_recipe())
    paths = paths or {}
    modes = modes or {}
    declarations = []
    entries = []
    for asset_id, media_type, data in assets or []:
        path = paths.get(asset_id, f"assets/{asset_id}.bin")
        declarations.append({
            "id": asset_id,
            "path": path,
            "media_type": media_type,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        })
        mode = modes.get(asset_id, stat.S_IFREG | 0o644)
        entries.append(entry(path, data, mode=mode, compression=compression))
    if declarations:
        document["assets"] = declarations
    recipe_bytes = compact(document)
    manifest = {
        "sref_package": {"version": "0.1.0"},
        "recipe": {
            "path": "recipe.json",
            "media_type": "application/json",
            "sha256": hashlib.sha256(recipe_bytes).hexdigest(),
            "size": len(recipe_bytes),
        },
        "assets": declarations,
    }
    return archive([
        entry("recipe.json", recipe_bytes),
        entry("manifest.json", compact(manifest)),
        *entries,
    ])


def bundle(members: list[tuple[str, str, bytes]]) -> bytes:
    manifest = {
        "format": "sref-bundle",
        "version": 1,
        "recipes": [
            {
                "member_id": member_id,
                "recipe_id": recipe_id,
                "path": f"recipes/{member_id}.sref",
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
            for member_id, recipe_id, data in members
        ],
    }
    return archive([
        entry("manifest.json", compact(manifest)),
        *(entry(f"recipes/{member_id}.sref", data) for member_id, _, data in members),
    ])


def understate(data: bytes, name: str, size: int) -> bytes:
    """Rewrites both ZIP headers of `name` to declare `size` expanded bytes."""
    patched = bytearray(data)
    encoded = name.encode()
    headers = ((b"PK\x03\x04", 22, 30), (b"PK\x01\x02", 24, 46))
    for signature, size_offset, name_offset in headers:
        index = patched.find(signature)
        while index >= 0:
            start = index + name_offset
            if patched[start : start + len(encoded)] == encoded:
                patched[index + size_offset : index + size_offset + 4] = size.to_bytes(4, "little")
            index = patched.find(signature, index + 1)
    return bytes(patched)


def encrypt_flag(data: bytes, name: str) -> bytes:
    """Sets the encryption bit on both ZIP headers of `name`."""
    patched = bytearray(data)
    encoded = name.encode()
    for signature, flag_offset, name_offset in ((b"PK\x03\x04", 6, 30), (b"PK\x01\x02", 8, 46)):
        index = patched.find(signature)
        while index >= 0:
            start = index + name_offset
            if patched[start : start + len(encoded)] == encoded:
                patched[index + flag_offset] |= 0x01
            index = patched.find(signature, index + 1)
    return bytes(patched)


def _asset(asset_id: str, data: bytes = b"asset bytes\n") -> tuple[str, str, bytes]:
    return asset_id, "application/octet-stream", data


class _Cases:
    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.entries: list[dict[str, Any]] = []

    def add(
        self,
        case_id: str,
        suffix: str,
        data: bytes,
        capabilities: list[str],
        expected: str,
        category: str = "",
        requirement: str = "",
    ) -> None:
        fixture = self.directory / f"{case_id}{suffix}"
        fixture.write_bytes(data)
        case: dict[str, Any] = {
            "id": f"adversarial-{case_id}",
            "capabilities": capabilities,
            "fixture": str(fixture),
            "expected": expected,
        }
        if category:
            case["error_category"] = category
        if requirement:
            case["requirement_id"] = requirement
        self.entries.append(case)


def cases(directory: pathlib.Path) -> list[dict[str, Any]]:
    """Writes every adversarial fixture into `directory` and returns its cases."""
    built = _Cases(directory)
    _archive_paths(built)
    _entry_types(built)
    _archive_metadata(built)
    _json_documents(built)
    _bundles(built)
    _bombs(built)
    _writer_requests(built)
    _fuzz(built)
    return built.entries


def _archive_paths(built: _Cases) -> None:
    reader = ["package-reader"]
    data = package(
        assets=[_asset("one", b"one"), _asset("two", b"two")],
        paths={"one": "assets/Photo.bin", "two": "assets/photo.bin"},
    )
    built.add(
        "case-colliding-assets", ".sref", data, reader,
        "invalid", "unsafe-archive", "duplicate-archive-entry",
    )
    for case_id, left, right in (
        ("unicode-colliding-assets", "assets/caf\u00e9.bin", "assets/cafe\u0301.bin"),
        ("fold-colliding-assets", "assets/STRASSE.bin", "assets/stra\u00dfe.bin"),
    ):
        data = package(
            assets=[_asset("one", b"one"), _asset("two", b"two")],
            paths={"one": left, "two": right},
        )
        built.add(case_id, ".sref", data, reader, "invalid")

    for case_id, path in (
        ("dot-path-segment", "assets/./dot.bin"),
        ("trailing-dot-dot", "assets/.."),
        ("nested-traversal", "assets/inner/../../escape.bin"),
        ("unc-path", "//server/share/asset.bin"),
        ("drive-relative-path", "C:asset.bin"),
        ("delete-character-path", "assets/del\x7f.bin"),
    ):
        data = package(assets=[_asset("hostile")], paths={"hostile": path})
        built.add(case_id, ".sref", data, reader, "invalid", "unsafe-archive")

    # The length limit is a policy; every reader needs one well below this.
    data = package(assets=[_asset("long")], paths={"long": "assets/" + "a" * 60_000 + ".bin"})
    built.add("overlong-path", ".sref", data, reader, "invalid")


def _entry_types(built: _Cases) -> None:
    for name, mode in (
        ("fifo", stat.S_IFIFO),
        ("character-device", stat.S_IFCHR),
        ("block-device", stat.S_IFBLK),
        ("socket", stat.S_IFSOCK),
    ):
        data = package(
            assets=[_asset("node")],
            modes={"node": mode | 0o600},
            compression=zipfile.ZIP_STORED,
        )
        built.add(
            f"{name}-entry", ".sref", data, ["package-reader"],
            "invalid", "unsafe-archive", "nonregular-archive-entry",
        )


def _archive_metadata(built: _Cases) -> None:
    reader = ["package-reader"]
    filler = b"0123456789abcdef" * 256
    understated = understate(
        package(assets=[_asset("filler", filler)]), "assets/filler.bin", 16
    )
    built.add("understated-entry-size", ".sref", understated, reader, "invalid")

    overstated = understate(
        package(assets=[_asset("filler", filler)]), "assets/filler.bin", 1 << 31
    )
    built.add("overstated-entry-size", ".sref", overstated, reader, "invalid")

    encrypted = encrypt_flag(package(assets=[_asset("secret")]), "assets/secret.bin")
    built.add("encrypted-entry", ".sref", encrypted, reader, "invalid")

    valid = package()
    built.add("truncated-archive", ".sref", valid[: len(valid) // 2], reader, "invalid")
    built.add("trailing-garbage-directory", ".sref", valid + b"PK\x05\x06" + bytes(18), reader, "invalid")


def _json_documents(built: _Cases) -> None:
    reader = ["json-reader"]
    depth = 100_000
    built.add(
        "deep-nesting", ".recipe.json",
        ("[" * depth + "]" * depth).encode(), reader, "invalid",
    )

    deep_member = minimal_recipe()
    deep_member["title"] = "PLACEHOLDER"
    text = compact(deep_member).decode().replace(
        '"PLACEHOLDER"', "[" * depth + "]" * depth
    )
    built.add("deep-nesting-inside-document", ".recipe.json", text.encode(), reader, "invalid")

    built.add(
        "huge-integer", ".recipe.json",
        compact(minimal_recipe()).replace(b'"Minimal Recipe"', b"1" * 200_000),
        reader, "invalid",
    )
    built.add(
        "overflowing-number", ".recipe.json",
        compact(minimal_recipe()).replace(b'"Minimal Recipe"', b"1e1000000"),
        reader, "invalid",
    )
    built.add(
        "malformed-utf8", ".recipe.json",
        compact(minimal_recipe()).replace(b"Minimal Recipe", b"Minimal \xff Recipe"),
        reader, "invalid", "invalid-artifact",
    )
    built.add(
        "overlong-utf8", ".recipe.json",
        compact(minimal_recipe()).replace(b"Minimal Recipe", b"Minimal \xc0\xaf Recipe"),
        reader, "invalid", "invalid-artifact",
    )
    many_keys = b'{"' + b'":0,"'.join(str(index).encode() for index in range(200_000)) + b'":0}'
    built.add("wide-object", ".recipe.json", many_keys, reader, "invalid")


def _bundles(built: _Cases) -> None:
    reader = ["bundle-reader"]
    member = package()
    built.add(
        "case-colliding-members", ".srefbundle",
        bundle([("r000001", "minimal", member), ("R000001", "minimal", member)]),
        reader, "invalid", "unsafe-archive",
    )

    hostile_member = package(
        assets=[_asset("node")],
        modes={"node": stat.S_IFIFO | 0o600},
        compression=zipfile.ZIP_STORED,
    )
    built.add(
        "member-with-nonregular-entry", ".srefbundle",
        bundle([("r000001", "minimal", hostile_member)]),
        reader, "invalid",
    )

    traversal_member = package(assets=[_asset("hostile")], paths={"hostile": "../escape.bin"})
    built.add(
        "member-with-traversal", ".srefbundle",
        bundle([("r000001", "minimal", traversal_member)]),
        reader, "invalid",
    )

    nested = bundle([("r000001", "minimal", member)])
    built.add(
        "bundle-as-member", ".srefbundle",
        bundle([("r000001", "minimal", nested)]),
        reader, "invalid",
    )


def _bombs(built: _Cases) -> None:
    """Expansion bombs. Their limits are policies, so any normative answer
    within the timeout passes; a crash or a timeout does not."""
    zeros = bytes(BOMB_BYTES)
    bomb = package(assets=[_asset("bomb", zeros)])
    built.add("package-expansion-bomb", ".sref", bomb, ["package-reader"], "any")
    built.add(
        "bundle-member-expansion-bomb", ".srefbundle",
        bundle([("r000001", "minimal", bomb)]),
        ["bundle-reader"], "any",
    )


def _writer_requests(built: _Cases) -> None:
    """Requests a writer must refuse rather than write into an archive."""
    for case_id, path in (
        ("writer-traversal-path", "../escape.bin"),
        ("writer-absolute-path", "/etc/escape.bin"),
        ("writer-backslash-path", "assets\\escape.bin"),
        ("writer-control-character-path", "assets/bell\x07.bin"),
    ):
        data = package(assets=[_asset("hostile")], paths={"hostile": path})
        built.add(case_id, ".sref", data, ["package-writer"], "invalid")
        built.add(
            f"{case_id}-in-bundle", ".srefbundle",
            bundle([("r000001", "minimal", data)]), ["bundle-writer"], "invalid",
        )

    colliding = package(
        assets=[_asset("one", b"one"), _asset("two", b"two")],
        paths={"one": "assets/Photo.bin", "two": "assets/photo.bin"},
    )
    built.add("writer-case-colliding-assets", ".sref", colliding, ["package-writer"], "invalid")


def _fuzz(built: _Cases) -> None:
    generator = random.Random(FUZZ_SEED)
    for index in range(FUZZ_CASES):
        data = generator.randbytes(generator.randrange(0, 1025))
        built.add(f"random-bytes-{index:02d}", ".sref", data, ["package-reader"], "invalid")
        built.add(f"random-bundle-bytes-{index:02d}", ".srefbundle", data, ["bundle-reader"], "invalid")
        built.add(f"random-json-bytes-{index:02d}", ".recipe.json", data, ["json-reader"], "invalid")

    import artifact

    fixture_bytes = (ROOT / "tests/packages/valid-with-asset.sref").read_bytes()
    with zipfile.ZipFile(io.BytesIO(fixture_bytes)) as fixture:
        fixture_id = json.loads(fixture.read("recipe.json"))["id"]
    recipe = minimal_recipe()
    sources = [
        (recipe["id"], package(recipe)),
        (recipe["id"], package(recipe, assets=[_asset("photo", b"photo bytes " * 32)])),
        (fixture_id, fixture_bytes),
    ]
    for index in range(MUTATION_CASES):
        recipe_id, original = sources[index % len(sources)]
        source = bytearray(original)
        for _ in range(generator.randrange(1, 9)):
            position = generator.randrange(len(source))
            source[position] = generator.randrange(256)
        mutated = bytes(source)
        expected = "invalid" if artifact.problems(mutated, "package-writer") else "valid"
        built.add(f"mutated-package-{index:02d}", ".sref", mutated, ["package-reader"], expected)
        wrapped = bundle([("r000001", recipe_id, mutated)])
        expected = "invalid" if artifact.problems(wrapped, "bundle-writer") else "valid"
        built.add(f"mutated-bundle-{index:02d}", ".srefbundle", wrapped, ["bundle-reader"], expected)

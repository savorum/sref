#!/usr/bin/env python3
"""Deterministic adversarial tests for SREF's untrusted-input boundaries.

The committed conformance archives prove particular published error
categories. These tests serve a different purpose: generate hostile shapes at
runtime, turn large production limits down to cheap test-sized ceilings, and
prove that the canonical validator fails closed without giant binary fixtures.
"""

from __future__ import annotations

import json
import pathlib
import random
import stat
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import adversarial
import artifact
import validate
from adversarial import archive, bundle, compact, entry, package, understate


ROOT = pathlib.Path(__file__).resolve().parent.parent


class ValidatorTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.recipe_validator = validate.validator("recipe.schema.json")
        cls.manifest_validator = validate.validator("manifest.schema.json")
        cls.bundle_validator = validate.validator("bundle-manifest.schema.json")
        registry = validate.load_json(ROOT / "registry/units.json")
        cls.units = {unit["id"]: unit for unit in registry["units"]}

    def package_errors(self, data: bytes) -> list[str]:
        return validate.validate_package_bytes(
            data, self.recipe_validator, self.manifest_validator, self.units
        )

    def bundle_errors(self, data: bytes) -> list[str]:
        with tempfile.NamedTemporaryFile(suffix=".srefbundle") as handle:
            handle.write(data)
            handle.flush()
            return validate.validate_bundle(
                pathlib.Path(handle.name),
                self.recipe_validator,
                self.manifest_validator,
                self.bundle_validator,
                self.units,
            )


class StrictJSON(ValidatorTestCase):
    def test_pathological_nesting_is_refused_before_the_recursive_parser(self):
        data = ("[" * (validate.MAX_JSON_DEPTH + 1) + "]" * (validate.MAX_JSON_DEPTH + 1)).encode()
        with self.assertRaisesRegex(validate.JSONDepthError, "depth limit"):
            validate.load_json_bytes(data)

    def test_brackets_and_escaped_quotes_inside_strings_do_not_spend_depth(self):
        value = '[{\\"still a string\\":[]}]' * 200
        self.assertEqual(validate.load_json_bytes(compact({"value": value})), {"value": value})

    def test_a_huge_integer_is_refused_before_arbitrary_precision_allocation(self):
        data = b"1" * (validate.MAX_JSON_NUMBER_CHARACTERS + 1)
        with self.assertRaisesRegex(validate.JSONNumberLimitError, "digit limit"):
            validate.load_json_bytes(data)

    def test_a_finite_looking_number_that_overflows_binary_float_is_refused(self):
        with self.assertRaisesRegex(validate.NonFiniteNumberError, "nonfinite"):
            validate.load_json_bytes(b"1e1000000")

    def test_malformed_utf8_is_refused(self):
        with self.assertRaises(UnicodeDecodeError):
            validate.load_json_bytes(b'{"title":"\xff"}')

    def test_seeded_json_byte_fuzz_never_leaks_an_unexpected_exception(self):
        generator = random.Random(0x53524546)
        expected = (
            json.JSONDecodeError,
            UnicodeDecodeError,
            validate.DuplicateKeyError,
            validate.JSONDepthError,
            validate.JSONNumberLimitError,
            validate.NonFiniteNumberError,
        )
        for _ in range(500):
            data = generator.randbytes(generator.randrange(0, 257))
            try:
                validate.load_json_bytes(data)
            except expected:
                pass


class ArchivePreflight(ValidatorTestCase):
    def test_entry_limit_applies_before_opening_an_archive_with_trailing_bytes(self):
        data = package() + b"trailer"
        with mock.patch.object(validate, "MAX_ARCHIVE_ENTRIES", 1), mock.patch.object(
            validate.zipfile, "ZipFile"
        ) as open_zip:
            self.assertEqual(self.package_errors(data), ["package exceeds archive-entry limit"])
        open_zip.assert_not_called()

    def collision_errors(self, left: str, right: str) -> list[str]:
        return self.package_errors(archive([
            entry("recipe.json", b"{}"),
            entry("manifest.json", b"{}"),
            entry(left, b"one"),
            entry(right, b"two"),
        ]))

    def test_case_colliding_paths_are_duplicates(self):
        errors = self.collision_errors("assets/Photo.jpg", "assets/photo.jpg")
        self.assertTrue(any("duplicate archive entry" in error for error in errors), errors)

    def test_composed_and_decomposed_unicode_paths_are_duplicates(self):
        errors = self.collision_errors("assets/caf\u00e9.txt", "assets/cafe\u0301.txt")
        self.assertTrue(any("duplicate archive entry" in error for error in errors), errors)

    def test_path_attacks_are_refused_before_extraction(self):
        attacks = {
            "../escape": "unsafe path segment",
            "/absolute": "absolute path",
            "C:/drive": "drive-letter path",
            "assets\\backslash": "backslash in path",
            "assets//empty": "unsafe path segment",
            "assets/./dot": "unsafe path segment",
            "assets/control\x01": "control character in path",
        }
        for path, marker in attacks.items():
            with self.subTest(path=path):
                self.assertTrue(any(
                    marker in error
                    for error in validate.path_errors(path, "entry")
                ))

    def test_every_nonregular_unix_entry_type_is_refused(self):
        for mode in (stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK):
            with self.subTest(mode=mode):
                errors = self.package_errors(archive([
                    entry("recipe.json", b"{}"),
                    entry("manifest.json", b"{}"),
                    entry("assets/node", b"target", mode=mode | 0o600),
                ]))
                self.assertTrue(any("nonregular archive entry" in error for error in errors), errors)

    def test_paths_have_a_finite_length_policy(self):
        path = "assets/" + "a" * validate.MAX_PATH_LENGTH
        self.assertTrue(any("path exceeds length limit" in error for error in validate.path_errors(path, "entry")))


class ResourceCeilings(ValidatorTestCase):
    def test_every_package_archive_ceiling_is_reachable_with_small_inputs(self):
        data = archive([
            entry("recipe.json", b"{}"),
            entry("manifest.json", b"{}"),
            entry("assets/filler", b"0" * 256, compression=zipfile.ZIP_DEFLATED),
        ])
        probes = (
            ("MAX_PACKAGE_BYTES", 8, "compressed-byte limit"),
            ("MAX_ARCHIVE_ENTRIES", 2, "archive-entry limit"),
            ("MAX_EXPANDED_BYTES", 64, "expanded-byte limit"),
            ("MAX_ENTRY_BYTES", 64, "entry assets/filler exceeds byte limit"),
            ("MAX_COMPRESSION_RATIO", 2, "compression-ratio limit"),
        )
        for name, ceiling, marker in probes:
            with self.subTest(limit=name), mock.patch.object(validate, name, ceiling):
                errors = self.package_errors(data)
                self.assertTrue(any(marker in error for error in errors), errors)

    def test_every_outer_bundle_ceiling_is_reachable_with_small_inputs(self):
        data = archive([
            entry("manifest.json", b"{}"),
            entry("recipes/r000001.sref", b"0" * 256, compression=zipfile.ZIP_DEFLATED),
            entry("recipes/r000002.sref", b"0" * 256, compression=zipfile.ZIP_DEFLATED),
        ])
        probes = (
            ("MAX_BUNDLE_BYTES", 8, "compressed-byte limit"),
            ("MAX_BUNDLE_MEMBERS", 1, "member limit"),
            ("MAX_EXPANDED_BYTES", 64, "expanded-byte limit"),
            ("MAX_ENTRY_BYTES", 64, "entry recipes/r000001.sref exceeds byte limit"),
            ("MAX_COMPRESSION_RATIO", 2, "compression-ratio limit"),
        )
        for name, ceiling, marker in probes:
            with self.subTest(limit=name), mock.patch.object(validate, name, ceiling):
                errors = self.bundle_errors(data)
                self.assertTrue(any(marker in error for error in errors), errors)

    def test_package_and_bundle_manifests_have_a_byte_limit(self):
        oversized = b'{"padding":"' + b"x" * 128 + b'"}'
        package_bytes = archive([
            entry("recipe.json", b"{}"),
            entry("manifest.json", oversized),
        ])
        bundle_bytes = archive([entry("manifest.json", oversized)])
        with mock.patch.object(validate, "MAX_JSON_BYTES", 64):
            self.assertIn("manifest.json exceeds JSON byte limit", self.package_errors(package_bytes))
            self.assertIn("manifest.json exceeds JSON byte limit", self.bundle_errors(bundle_bytes))

    def test_a_compression_bomb_inside_a_bundle_member_is_checked_recursively(self):
        inner = package(assets=[("bomb", "application/octet-stream", b"0" * 4096)])
        outer = bundle([("r000001", "minimal", inner)])
        with mock.patch.object(validate, "MAX_COMPRESSION_RATIO", 5):
            errors = self.bundle_errors(outer)
        self.assertTrue(any(
            "bundle member r000001" in error and "compression-ratio limit" in error
            for error in errors
        ), errors)

    def test_seeded_archive_byte_fuzz_always_returns_a_diagnostic(self):
        generator = random.Random(0x5A4950)
        for _ in range(250):
            data = generator.randbytes(generator.randrange(0, 513))
            self.assertTrue(self.package_errors(data))
            self.assertTrue(self.bundle_errors(data))


class StreamedBytes(ValidatorTestCase):
    def test_an_understated_entry_is_not_accepted_at_its_declared_size(self):
        data = understate(
            package(assets=[("filler", "application/octet-stream", b"0" * 4096)]),
            "assets/filler.bin",
            16,
        )
        with mock.patch.object(validate, "MAX_ENTRY_BYTES", 1024):
            self.assertTrue(self.package_errors(data))

    def test_streamed_bytes_are_held_to_the_entry_limit(self):
        data = package(assets=[("filler", "application/octet-stream", b"0" * 4096)])
        with mock.patch.object(validate, "MAX_ENTRY_BYTES", 1024):
            errors = self.package_errors(data)
        self.assertTrue(any("exceeds byte limit" in error for error in errors), errors)

    def test_bundle_expanded_byte_budget_is_shared_across_members(self):
        first = package(assets=[("a", "application/octet-stream", b"a" * 800)])
        second = package(assets=[("b", "application/octet-stream", b"b" * 800)])
        outer = bundle([("r000001", "minimal", first), ("r000002", "minimal", second)])
        with mock.patch.object(validate, "MAX_EXPANDED_BYTES", 2400):
            errors = self.bundle_errors(outer)
        self.assertTrue(any("expanded-byte limit" in error for error in errors), errors)


class EcmaPatterns(ValidatorTestCase):
    def test_a_final_newline_does_not_satisfy_an_anchored_pattern(self):
        path = ROOT / "tests/valid/minimal.recipe.json"
        document = json.loads(path.read_text(encoding="utf-8"))
        document["id"] = document["id"] + "\n"
        self.assertTrue(list(self.recipe_validator.iter_errors(document)))

    def test_a_dollar_inside_a_character_class_is_literal(self):
        self.assertEqual(validate.ecma_anchors("^[$a]+$"), "^[$a]+\\Z")


class StructuralWork(ValidatorTestCase):
    def test_thousand_scale_recipe_collections_have_finite_schema_caps(self):
        schema = validate.load_json(ROOT / "schema/recipe.schema.json")
        probes = (
            (schema["properties"]["ingredient_sections"], 1000),
            (schema["properties"]["instruction_sections"], 1000),
            (schema["properties"]["assets"], 10000),
            (schema["$defs"]["ingredientSection"]["properties"]["ingredients"], 10000),
            (schema["$defs"]["instructionSection"]["properties"]["steps"], 10000),
        )
        for definition, expected in probes:
            with self.subTest(expected=expected):
                self.assertEqual(definition["maxItems"], expected)
                limit_validator = validate.Draft202012Validator(
                    {"type": "array", "maxItems": definition["maxItems"]}
                )
                errors = list(limit_validator.iter_errors([None] * (expected + 1)))
                self.assertTrue(any(error.validator == "maxItems" for error in errors))

    def test_rationals_are_bounded_before_fraction_construction(self):
        with self.assertRaisesRegex(ValueError, "unsigned 64-bit"):
            validate.rational(str(validate.UINT64_MAX + 1))

    def test_unit_conversion_cycles_remain_a_rejected_graph(self):
        registry = validate.load_json(ROOT / "tests/registry/conversion-cycle.json")
        errors = validate.registry_semantic_errors(registry)
        self.assertTrue(any("conversion cycle" in error for error in errors), errors)

    def test_misleading_asset_media_type_is_never_used_to_decode_content(self):
        hostile = b"<svg><script>not executed</script></svg>"
        errors = self.package_errors(package(assets=[("photo", "image/png", hostile)]))
        self.assertEqual(errors, [])


class GeneratedAdversarialCases(unittest.TestCase):
    VALIDATED_AS = {
        "json-reader": "json-writer",
        "package-reader": "package-writer",
        "bundle-reader": "bundle-writer",
        "package-writer": "package-writer",
        "bundle-writer": "bundle-writer",
    }

    def test_every_generated_case_has_a_canonical_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            cases = adversarial.cases(pathlib.Path(directory))
            self.assertEqual(len({case["id"] for case in cases}), len(cases))
            for case in cases:
                data = pathlib.Path(case["fixture"]).read_bytes()
                for capability in case["capabilities"]:
                    with self.subTest(case=case["id"], capability=capability):
                        if case.get("error_category"):
                            self.assertIn(case["error_category"], validate.FAILURE_CATEGORIES)
                        problems = artifact.problems(data, self.VALIDATED_AS[capability])
                        if case["expected"] == "invalid":
                            self.assertTrue(problems, "the canonical validator accepted it")
                        elif case["expected"] == "valid":
                            self.assertEqual(problems, [])


class LanguageTags(unittest.TestCase):
    def test_private_use_is_case_insensitive(self):
        for language in ("X-foo", "en-X-foo", "en-a-foo-X-a-foo-a-foo"):
            with self.subTest(language=language):
                self.assertEqual(validate.language_tag_errors(language, "language"), [])

    def test_variants_and_extension_singletons_are_unique(self):
        for language in ("en-scotland-SCOTLAND", "en-a-foo-A-bar"):
            with self.subTest(language=language):
                self.assertTrue(validate.language_tag_errors(language, "language"))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Unit tests for parse_semver and is_newer in check_dn_updates.py."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).with_name("check_dn_updates.py")
_spec = importlib.util.spec_from_file_location("check_dn_updates", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
check_dn_updates = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_dn_updates)

parse_semver = check_dn_updates.parse_semver
is_newer = check_dn_updates.is_newer


class ParseSemverTests(unittest.TestCase):
    def test_stable_version(self) -> None:
        self.assertEqual(parse_semver("1.2.3"), (1, 2, 3, 1, ""))

    def test_v_prefix_and_surrounding_whitespace(self) -> None:
        self.assertEqual(parse_semver("  v0.10.2  "), (0, 10, 2, 1, ""))

    def test_prerelease_sorts_below_stable(self) -> None:
        self.assertEqual(parse_semver("2.0.0-beta.1"), (2, 0, 0, 0, "beta.1"))
        self.assertLess(
            parse_semver("2.0.0-beta.1"), parse_semver("2.0.0")  # type: ignore[operator]
        )

    def test_build_metadata_is_ignored_in_tuple(self) -> None:
        self.assertEqual(parse_semver("1.4.0+build.7"), (1, 4, 0, 1, ""))
        self.assertEqual(
            parse_semver("1.4.0+build.7"), parse_semver("1.4.0")  # type: ignore[operator]
        )

    def test_prerelease_with_build_metadata(self) -> None:
        self.assertEqual(
            parse_semver("1.0.0-rc.1+sha.abc"), (1, 0, 0, 0, "rc.1")
        )

    def test_multi_digit_and_large_numbers(self) -> None:
        self.assertEqual(parse_semver("10.20.300"), (10, 20, 300, 1, ""))

    def test_invalid_versions_return_none(self) -> None:
        for bad in ("", "1", "1.2", "1.2.3.4", "v1.2.x", "release-1.2.3", "1.2.3-"):
            with self.subTest(version=bad):
                self.assertIsNone(parse_semver(bad))


class IsNewerTests(unittest.TestCase):
    def test_empty_candidate_is_never_newer(self) -> None:
        self.assertFalse(is_newer("", "1.0.0"))
        self.assertFalse(is_newer("", None))

    def test_missing_current_treats_any_candidate_as_newer(self) -> None:
        self.assertTrue(is_newer("1.0.0", None))
        self.assertTrue(is_newer("1.0.0", ""))

    def test_compares_semver_ordering(self) -> None:
        self.assertTrue(is_newer("1.2.4", "1.2.3"))
        self.assertFalse(is_newer("1.2.3", "1.2.4"))
        self.assertFalse(is_newer("1.2.3", "1.2.3"))
        self.assertTrue(is_newer("2.0.0", "1.99.99"))
        self.assertTrue(is_newer("0.10.0", "0.9.9"))

    def test_v_prefix_is_accepted(self) -> None:
        self.assertTrue(is_newer("v1.2.4", "1.2.3"))
        self.assertFalse(is_newer("v1.2.3", "1.2.3"))

    def test_stable_is_newer_than_prerelease_of_same_base(self) -> None:
        self.assertTrue(is_newer("1.0.0", "1.0.0-beta.1"))
        self.assertFalse(is_newer("1.0.0-beta.1", "1.0.0"))
        self.assertTrue(is_newer("1.0.0-beta.2", "1.0.0-beta.1"))

    def test_build_metadata_does_not_make_version_newer(self) -> None:
        self.assertFalse(is_newer("1.0.0+new", "1.0.0"))
        self.assertFalse(is_newer("1.0.0+new", "1.0.0+old"))

    def test_prerelease_base_version_is_compared(self) -> None:
        self.assertTrue(is_newer("1.0.1-alpha", "1.0.0"))
        self.assertFalse(is_newer("0.9.9", "1.0.0-alpha"))

    def test_unparseable_versions_fall_back_to_inequality(self) -> None:
        self.assertTrue(is_newer("custom-new", "custom-old"))
        self.assertFalse(is_newer("same", "same"))
        self.assertTrue(is_newer("1.2.3", "not-a-version"))
        self.assertTrue(is_newer("not-a-version", "1.2.3"))
        self.assertFalse(is_newer("not-a-version", "not-a-version"))


if __name__ == "__main__":
    unittest.main()

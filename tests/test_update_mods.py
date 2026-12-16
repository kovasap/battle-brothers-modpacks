import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from email.message import Message
from pathlib import Path
from unittest import mock

import update_mods as um


def make_http_error(code: int, message: str = "", headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    hdrs = Message()
    if headers:
        for k, v in headers.items():
            hdrs[k] = v
    body = json.dumps({"message": message}).encode("utf-8") if message else b""
    exc = urllib.error.HTTPError(
        url="https://example.test",
        code=code,
        msg=message or f"HTTP {code}",
        hdrs=hdrs,
        fp=io.BytesIO(body),
    )
    exc.parsed_body = body.decode("utf-8")
    return exc


class FakeHttpClient(um.HttpClient):
    def __init__(self, json_responses: dict[str, object], downloads: dict[str, bytes] | None = None) -> None:
        super().__init__(timeout=5.0)
        self.json_responses = json_responses
        self.downloads = downloads or {}
        self.json_calls: list[tuple[str, dict[str, str] | None]] = []
        self.download_calls: list[tuple[str, Path]] = []

    def get_json(self, url: str, headers: dict[str, str] | None = None):
        self.json_calls.append((url, headers))
        if url not in self.json_responses:
            raise AssertionError(f"Unexpected get_json URL: {url}")
        resp = self.json_responses[url]
        if isinstance(resp, Exception):
            raise resp
        return resp

    def download_file(self, url: str, dest_path: Path, headers: dict[str, str] | None = None) -> int:
        self.download_calls.append((url, dest_path))
        if url not in self.downloads:
            raise AssertionError(f"Unexpected download URL: {url}")
        payload = self.downloads[url]
        if isinstance(payload, Exception):
            raise payload
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(payload)
        return len(payload)


class FakeGitClient(um.GitClient):
    def __init__(self, commits: dict[tuple[str, str | None], str], tree_builder) -> None:
        super().__init__(timeout=5.0)
        self.commits = commits
        self.tree_builder = tree_builder
        self.ls_remote_calls: list[tuple[str, str | None]] = []
        self.clone_calls: list[tuple[str, Path, str | None]] = []

    def get_remote_commit(self, repo_url: str, ref: str | None = None) -> str:
        self.ls_remote_calls.append((repo_url, ref))
        key = (repo_url, ref)
        if key not in self.commits:
            raise AssertionError(f"Unexpected get_remote_commit: {key}")
        return self.commits[key]

    def clone_repo(self, repo_url: str, dest_dir: Path, ref: str | None = None) -> None:
        self.clone_calls.append((repo_url, dest_dir, ref))
        dest_dir.mkdir(parents=True, exist_ok=True)
        self.tree_builder(repo_url, dest_dir, ref)


class ParsingTests(unittest.TestCase):
    def test_parse_mod_list_lines(self) -> None:
        lines = [
            "# Full-line comment",
            "   ",
            "msu  https://github.com/MSUTeam/MSU",
            "reforged_core  https://github.com/Battle-Modders/mod-reforged   mod_reforged_core*.zip  # inline comment",
            'more_perk_trees  https://www.nexusmods.com/battlebrothers/mods/880 "More Perk Trees*.zip"',
            "msu_nexus  https://www.nexusmods.com/battlebrothers/mods/479?tab=files # trailing",
        ]
        entries = um.parse_mod_list_lines(lines)
        self.assertEqual(
            entries,
            [
                um.ModEntry("https://github.com/MSUTeam/MSU", None),
                um.ModEntry("https://github.com/Battle-Modders/mod-reforged", "mod_reforged_core*.zip"),
                um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/880", "More Perk Trees*.zip"),
                um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/479?tab=files", None),
            ],
        )

    def test_parse_mod_list_lines_missing_url_raises(self) -> None:
        with self.assertRaises(um.ModUpdaterError):
            um.parse_mod_list_lines(["mod_without_url"])

    def test_parse_mod_list_lines_without_name_prefix(self) -> None:
        entries = um.parse_mod_list_lines(
            ["https://github.com/MSUTeam/MSU", "https://github.com/a/b *.zip"],
            expect_name_prefix=False,
        )
        self.assertEqual(
            entries,
            [
                um.ModEntry("https://github.com/MSUTeam/MSU", None),
                um.ModEntry("https://github.com/a/b", "*.zip"),
            ],
        )

    def test_parse_github_urls(self) -> None:
        cases = [
            ("https://github.com/MSUTeam/MSU", ("MSUTeam", "MSU", None)),
            ("https://github.com/MSUTeam/MSU/", ("MSUTeam", "MSU", None)),
            ("https://github.com/MSUTeam/MSU.git", ("MSUTeam", "MSU", None)),
            ("https://github.com/MSUTeam/MSU/releases", ("MSUTeam", "MSU", None)),
            ("https://github.com/MSUTeam/MSU/releases/latest", ("MSUTeam", "MSU", None)),
            ("https://github.com/MSUTeam/MSU/releases/tag/v1.9.0", ("MSUTeam", "MSU", "v1.9.0")),
        ]
        for url, expected in cases:
            provider, info = um.parse_mod_url(url)
            self.assertEqual(provider, "github")
            self.assertEqual((info["owner"], info["repo"], info["tag"]), expected)

    def test_parse_github_tree_urls(self) -> None:
        provider, info = um.parse_mod_url("https://github.com/Suor/battle-brothers-mods/tree/master/fun_facts")
        self.assertEqual(provider, "github")
        self.assertEqual(info["owner"], "Suor")
        self.assertEqual(info["repo"], "battle-brothers-mods")
        self.assertEqual(info["tree_ref"], "master")
        self.assertEqual(info["subpath"], "fun_facts")

        with self.assertRaises(um.ModUpdaterError):
            um.parse_mod_url("https://github.com/Suor/battle-brothers-mods/tree/master/../secret")

    def test_parse_nexus_urls(self) -> None:
        cases = [
            "https://www.nexusmods.com/battlebrothers/mods/479",
            "https://nexusmods.com/BattleBrothers/mods/479/",
            "https://www.nexusmods.com/battlebrothers/mods/479?tab=files&file_id=1234",
        ]
        for url in cases:
            provider, info = um.parse_mod_url(url)
            self.assertEqual(provider, "nexus")
            self.assertEqual(info, {"game": "battlebrothers", "mod_id": "479"})

    def test_parse_unsupported_url(self) -> None:
        with self.assertRaises(um.ModUpdaterError):
            um.parse_mod_url("https://example.com/some-mod.zip")


class GitHubUpdateTests(unittest.TestCase):
    def test_github_download_skip_and_replace_old(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "hardened"
            entry = um.ModEntry("https://github.com/MSUTeam/MSU")

            # Initial release v1.9.0
            client_v1 = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": {
                        "id": 100,
                        "tag_name": "v1.9.0",
                        "assets": [
                            {
                                "id": 1001,
                                "name": "mod_msu-1.9.0.zip",
                                "size": 5,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/mod_msu-1.9.0.zip",
                            },
                            {
                                "id": 1002,
                                "name": "checksums.sha256",
                                "size": 64,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/checksums.sha256",
                            },
                        ],
                    }
                },
                downloads={"https://cdn.test/mod_msu-1.9.0.zip": b"zipv1"},
            )

            buf = io.StringIO()
            s1 = um.update_mods([entry], target, client=client_v1, stream=buf)
            self.assertEqual(len(s1["downloaded"]), 1)
            self.assertEqual(len(s1["errors"]), 0)
            self.assertTrue((target / "mod_msu-1.9.0.zip").is_file())
            self.assertFalse((target / "checksums.sha256").exists())

            # Second run with same release -> skipped, no download
            client_v1_again = FakeHttpClient(
                json_responses=client_v1.json_responses,
                downloads={},
            )
            s2 = um.update_mods([entry], target, client=client_v1_again, stream=io.StringIO())
            self.assertEqual(len(s2["up_to_date"]), 1)
            self.assertEqual(len(s2["downloaded"]), 0)
            self.assertEqual(len(client_v1_again.download_calls), 0)

            # Third run with new release v1.10.0 -> downloads new zip & deletes v1.9.0 zip
            client_v2 = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": {
                        "id": 200,
                        "tag_name": "v1.10.0",
                        "assets": [
                            {
                                "id": 2001,
                                "name": "mod_msu-1.10.0.zip",
                                "size": 5,
                                "updated_at": "2026-02-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/mod_msu-1.10.0.zip",
                            }
                        ],
                    }
                },
                downloads={"https://cdn.test/mod_msu-1.10.0.zip": b"zipv2"},
            )
            s3 = um.update_mods([entry], target, client=client_v2, stream=io.StringIO())
            self.assertEqual(len(s3["downloaded"]), 1)
            self.assertEqual(s3["removed_old"], ["mod_msu-1.9.0.zip"])
            self.assertFalse((target / "mod_msu-1.9.0.zip").exists())
            self.assertEqual((target / "mod_msu-1.10.0.zip").read_bytes(), b"zipv2")

    def test_github_prerelease_fallback_and_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry("https://github.com/Battle-Modders/mod-reforged", "mod_reforged_core*.zip")
            client = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/Battle-Modders/mod-reforged/releases/latest": make_http_error(
                        404, "Not Found"
                    ),
                    "https://api.github.com/repos/Battle-Modders/mod-reforged/releases?per_page=30": [
                        {"id": 1, "draft": True, "tag_name": "v1.0.0-draft", "assets": []},
                        {
                            "id": 2,
                            "draft": False,
                            "prerelease": True,
                            "tag_name": "v0.9.4-beta",
                            "assets": [
                                {
                                    "id": 10,
                                    "name": "mod_reforged_core-0.9.4.zip",
                                    "size": 4,
                                    "updated_at": "2026-03-01T00:00:00Z",
                                    "browser_download_url": "https://cdn.test/core.zip",
                                },
                                {
                                    "id": 11,
                                    "name": "mod_reforged_assets-0.1.5.zip",
                                    "size": 4,
                                    "updated_at": "2026-03-01T00:00:00Z",
                                    "browser_download_url": "https://cdn.test/assets.zip",
                                },
                            ],
                        },
                    ],
                },
                downloads={"https://cdn.test/core.zip": b"core"},
            )
            s = um.update_mods([entry], target, client=client, stream=io.StringIO())
            self.assertEqual(len(s["downloaded"]), 1)
            self.assertTrue((target / "mod_reforged_core-0.9.4.zip").is_file())
            self.assertFalse((target / "mod_reforged_assets-0.1.5.zip").exists())

    def test_github_pattern_searches_earlier_releases_in_multi_patch_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry(
                "https://github.com/jcsato/bbros_mod_patches",
                "off_plus_reforged_patch*.zip",
            )
            client = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/jcsato/bbros_mod_patches/releases/latest": {
                        "id": 10,
                        "draft": False,
                        "prerelease": False,
                        "tag_name": "other-patch-2.0",
                        "assets": [
                            {
                                "id": 101,
                                "name": "other_patch_2.0.zip",
                                "size": 5,
                                "updated_at": "2026-11-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/other.zip",
                            }
                        ],
                    },
                    "https://api.github.com/repos/jcsato/bbros_mod_patches/releases?per_page=30": [
                        {
                            "id": 10,
                            "draft": False,
                            "prerelease": False,
                            "tag_name": "other-patch-2.0",
                            "assets": [
                                {
                                    "id": 101,
                                    "name": "other_patch_2.0.zip",
                                    "size": 5,
                                    "updated_at": "2026-11-01T00:00:00Z",
                                    "browser_download_url": "https://cdn.test/other.zip",
                                }
                            ],
                        },
                        {
                            "id": 9,
                            "draft": False,
                            "prerelease": False,
                            "tag_name": "off-plus-reforged-1.5",
                            "assets": [
                                {
                                    "id": 99,
                                    "name": "off_plus_reforged_patch_1.5.zip",
                                    "size": 5,
                                    "updated_at": "2026-10-01T00:00:00Z",
                                    "browser_download_url": "https://cdn.test/off_patch.zip",
                                }
                            ],
                        },
                    ],
                },
                downloads={"https://cdn.test/off_patch.zip": b"patch"},
            )
            s = um.update_mods([entry], target, client=client, stream=io.StringIO())
            self.assertEqual(len(s["downloaded"]), 1)
            self.assertEqual(len(s["errors"]), 0)
            self.assertTrue((target / "off_plus_reforged_patch_1.5.zip").is_file())

    def test_github_dedupes_multiple_versions_in_same_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry(
                "https://github.com/jcsato/bbros_mod_patches",
                "off_plus_reforged_patch*.zip",
            )
            client = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/jcsato/bbros_mod_patches/releases/latest": {
                        "id": 10,
                        "draft": False,
                        "prerelease": False,
                        "tag_name": "v1.0",
                        "assets": [
                            {
                                "id": 1,
                                "name": "off_plus_reforged_patch_1.2.zip",
                                "size": 3,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/1.2.zip",
                            },
                            {
                                "id": 2,
                                "name": "off_plus_reforged_patch_1.5.zip",
                                "size": 3,
                                "updated_at": "2026-05-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/1.5.zip",
                            },
                            {
                                "id": 3,
                                "name": "off_plus_reforged_patch_1.10.zip",
                                "size": 4,
                                "updated_at": "2026-06-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/1.10.zip",
                            },
                        ],
                    }
                },
                downloads={"https://cdn.test/1.10.zip": b"v110"},
            )
            s = um.update_mods([entry], target, client=client, stream=io.StringIO())
            self.assertEqual(len(s["downloaded"]), 1)
            self.assertEqual(s["downloaded"][0]["files"], ["off_plus_reforged_patch_1.10.zip"])
            self.assertTrue((target / "off_plus_reforged_patch_1.10.zip").is_file())
            self.assertFalse((target / "off_plus_reforged_patch_1.2.zip").exists())
            self.assertFalse((target / "off_plus_reforged_patch_1.5.zip").exists())

    def test_github_no_releases_falls_back_to_git_clone_and_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry("https://github.com/Enduriel/Career-Stats")
            repo_url = "https://github.com/Enduriel/Career-Stats.git"

            def populate(url: str, dest: Path, ref: str | None) -> None:
                (dest / ".git").mkdir()
                (dest / ".git" / "HEAD").write_text("ref: refs/heads/master\n")
                (dest / "README.md").write_text("readme")
                (dest / "Career Stats.sublime-project").write_text("{}")
                (dest / "scripts" / "!mods_preload").mkdir(parents=True)
                (dest / "scripts" / "!mods_preload" / "mod_career_stats.nut").write_text("// mod")
                (dest / "career_stats").mkdir()
                (dest / "career_stats" / "main.nut").write_text("// main")

            http = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/Enduriel/Career-Stats/releases/latest": {
                        "id": 1,
                        "tag_name": "1.0.1",
                        "assets": [],
                    }
                }
            )
            git1 = FakeGitClient({(repo_url, None): "aaaaaaa111111111111111111111111111111111"}, populate)
            s1 = um.update_mods([entry], target, client=http, git_client=git1, stream=io.StringIO())
            self.assertEqual(len(s1["downloaded"]), 1)
            self.assertEqual(len(s1["errors"]), 0)
            zip1 = target / "Career-Stats-aaaaaaa.zip"
            self.assertTrue(zip1.is_file())
            with zipfile.ZipFile(zip1) as zf:
                self.assertEqual(
                    zf.namelist(),
                    ["career_stats/main.nut", "scripts/!mods_preload/mod_career_stats.nut"],
                )

            # Second run with same commit SHA -> up-to-date, no clone!
            git1_again = FakeGitClient({(repo_url, None): "aaaaaaa111111111111111111111111111111111"}, populate)
            s2 = um.update_mods([entry], target, client=http, git_client=git1_again, stream=io.StringIO())
            self.assertEqual(len(s2["up_to_date"]), 1)
            self.assertEqual(len(git1_again.clone_calls), 0)

            # Third run with new commit SHA -> clones, zips, and removes old zip
            git2 = FakeGitClient({(repo_url, None): "bbbbbbb222222222222222222222222222222222"}, populate)
            s3 = um.update_mods([entry], target, client=http, git_client=git2, stream=io.StringIO())
            self.assertEqual(len(s3["downloaded"]), 1)
            self.assertEqual(s3["removed_old"], ["Career-Stats-aaaaaaa.zip"])
            self.assertFalse(zip1.exists())
            self.assertTrue((target / "Career-Stats-bbbbbbb.zip").is_file())

    def test_github_tree_subpath_uses_makefile_sources_and_dry_run_skips_clone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry("https://github.com/Suor/battle-brothers-mods/tree/master/fun_facts")
            repo_url = "https://github.com/Suor/battle-brothers-mods.git"

            def populate(url: str, dest: Path, ref: str | None) -> None:
                sub = dest / "fun_facts"
                (sub / "scripts").mkdir(parents=True)
                (sub / "scripts" / "mod.nut").write_text("// mod")
                (sub / "fun_facts").mkdir()
                (sub / "fun_facts" / "core.nut").write_text("// core")
                (sub / "tales").mkdir()
                (sub / "tales" / "notes.txt").write_text("ignored")
                (sub / "test.nut").write_text("ignored")
                (sub / "Makefile").write_text("MOD_NAME = fun_facts\nSOURCES = fun_facts scripts\n")

            # No GitHub Releases API calls should be made for /tree/ URLs
            http = FakeHttpClient(json_responses={})
            git = FakeGitClient({(repo_url, "master"): "1234567890abcdef1234567890abcdef12345678"}, populate)

            # Dry run checks commit SHA without cloning
            s_dry = um.update_mods([entry], target, client=http, git_client=git, dry_run=True, stream=io.StringIO())
            self.assertEqual(len(s_dry["downloaded"]), 1)
            self.assertEqual(len(git.clone_calls), 0)

            # Real run clones and packages only Makefile SOURCES
            s = um.update_mods([entry], target, client=http, git_client=git, stream=io.StringIO())
            self.assertEqual(len(s["downloaded"]), 1)
            self.assertEqual(len(s["errors"]), 0)
            out_zip = target / "fun_facts-1234567.zip"
            self.assertTrue(out_zip.is_file())
            with zipfile.ZipFile(out_zip) as zf:
                self.assertEqual(zf.namelist(), ["fun_facts/core.nut", "scripts/mod.nut"])


class NexusUpdateTests(unittest.TestCase):
    def _sample_files_payload(self) -> dict:
        return {
            "files": [
                {
                    "file_id": 100,
                    "name": "Old Main",
                    "file_name": "mod_test-123-1-0-1700000000.zip",
                    "version": "1.0",
                    "category_id": 4,
                    "category_name": "OLD_VERSION",
                    "is_primary": False,
                    "uploaded_timestamp": 1700000000,
                    "size_in_bytes": 10,
                },
                {
                    "file_id": 200,
                    "name": "Main Mod",
                    "file_name": "mod_test-123-2-0-1750000000.zip",
                    "version": "2.0",
                    "category_id": 1,
                    "category_name": "MAIN",
                    "is_primary": True,
                    "uploaded_timestamp": 1750000000,
                    "size_in_bytes": 7,
                },
                {
                    "file_id": 201,
                    "name": "Reforged Compatibility Patch",
                    "file_name": "mod_test_reforged_patch-123-2-0-1750000100.zip",
                    "version": "2.0",
                    "category_id": 3,
                    "category_name": "OPTIONAL",
                    "is_primary": False,
                    "uploaded_timestamp": 1750000100,
                    "size_in_bytes": 5,
                },
            ]
        }

    def test_nexus_premium_download_and_optional_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entries = [
                um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/123"),
                um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/123", "*reforged*"),
            ]
            client = FakeHttpClient(
                json_responses={
                    "https://api.nexusmods.com/v1/games/battlebrothers/mods/123/files.json": self._sample_files_payload(),
                    "https://api.nexusmods.com/v1/games/battlebrothers/mods/123/files/200/download_link.json": [
                        {"name": "CDN", "URI": "https://nexus-cdn.test/main.zip"}
                    ],
                    "https://api.nexusmods.com/v1/games/battlebrothers/mods/123/files/201/download_link.json": [
                        {"name": "CDN", "URI": "https://nexus-cdn.test/patch.zip"}
                    ],
                },
                downloads={
                    "https://nexus-cdn.test/main.zip": b"mainzip",
                    "https://nexus-cdn.test/patch.zip": b"patch",
                },
            )
            s = um.update_mods(entries, target, client=client, nexus_api_key="test-key", stream=io.StringIO())
            self.assertEqual(len(s["downloaded"]), 2)
            self.assertEqual(len(s["errors"]), 0)
            self.assertEqual((target / "mod_test-123-2-0-1750000000.zip").read_bytes(), b"mainzip")
            self.assertEqual((target / "mod_test_reforged_patch-123-2-0-1750000100.zip").read_bytes(), b"patch")

    def test_nexus_free_account_403_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/123")
            client = FakeHttpClient(
                json_responses={
                    "https://api.nexusmods.com/v1/games/battlebrothers/mods/123/files.json": self._sample_files_payload(),
                    "https://api.nexusmods.com/v1/games/battlebrothers/mods/123/files/200/download_link.json": make_http_error(
                        403, "You don't have permission to get download links from the API"
                    ),
                },
            )
            buf = io.StringIO()
            with mock.patch("webbrowser.open") as mock_open:
                s = um.update_mods(
                    [entry],
                    target,
                    client=client,
                    nexus_api_key="free-key",
                    open_browser=True,
                    stream=buf,
                )
            self.assertEqual(len(s["errors"]), 0)
            self.assertEqual(len(s["manual"]), 1)
            expected_url = "https://www.nexusmods.com/battlebrothers/mods/123?tab=files&file_id=200"
            self.assertEqual(s["manual"][0]["manual_url"], expected_url)
            mock_open.assert_called_once_with(expected_url)

    def test_nexus_adopts_existing_file_without_calling_download_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            target.mkdir()
            (target / "mod_test-123-2-0-1750000000.zip").write_bytes(b"1234567")
            entry = um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/123")
            client = FakeHttpClient(
                json_responses={
                    "https://api.nexusmods.com/v1/games/battlebrothers/mods/123/files.json": self._sample_files_payload(),
                    # Notice download_link.json is intentionally absent — must not be called!
                },
            )
            s = um.update_mods([entry], target, client=client, nexus_api_key="free-key", stream=io.StringIO())
            self.assertEqual(len(s["up_to_date"]), 1)
            self.assertEqual(len(s["manual"]), 0)
            self.assertEqual(len(s["errors"]), 0)

    def test_dry_run_does_not_create_dir_or_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "new_pack"
            entry = um.ModEntry("https://github.com/MSUTeam/MSU")
            client = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": {
                        "id": 1,
                        "tag_name": "v1.0.0",
                        "assets": [
                            {
                                "id": 10,
                                "name": "mod_msu-1.0.0.zip",
                                "size": 123,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/mod.zip",
                            }
                        ],
                    }
                },
            )
            s = um.update_mods([entry], target, client=client, dry_run=True, stream=io.StringIO())
            self.assertEqual(len(s["downloaded"]), 1)
            self.assertFalse(target.exists())
            self.assertEqual(len(client.download_calls), 0)

    def test_keep_old_and_force_same_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry("https://github.com/MSUTeam/MSU")

            client_v1 = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": {
                        "id": 1,
                        "tag_name": "v1.0.0",
                        "assets": [
                            {
                                "id": 10,
                                "name": "mod_msu-1.0.0.zip",
                                "size": 2,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/v1.zip",
                            }
                        ],
                    }
                },
                downloads={"https://cdn.test/v1.zip": b"v1"},
            )
            um.update_mods([entry], target, client=client_v1, stream=io.StringIO())

            # --force with identical filename must keep the freshly downloaded file
            um.update_mods([entry], target, client=client_v1, force=True, stream=io.StringIO())
            self.assertEqual((target / "mod_msu-1.0.0.zip").read_bytes(), b"v1")

            # --keep-old preserves v1.0.0 when upgrading to v2.0.0
            client_v2 = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": {
                        "id": 2,
                        "tag_name": "v2.0.0",
                        "assets": [
                            {
                                "id": 20,
                                "name": "mod_msu-2.0.0.zip",
                                "size": 2,
                                "updated_at": "2026-02-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/v2.zip",
                            }
                        ],
                    }
                },
                downloads={"https://cdn.test/v2.zip": b"v2"},
            )
            s = um.update_mods([entry], target, client=client_v2, keep_old=True, stream=io.StringIO())
            self.assertEqual(s["removed_old"], [])
            self.assertTrue((target / "mod_msu-1.0.0.zip").is_file())
            self.assertTrue((target / "mod_msu-2.0.0.zip").is_file())

    def test_missing_nexus_key_reports_error_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entries = [
                um.ModEntry("https://www.nexusmods.com/battlebrothers/mods/123"),
                um.ModEntry("https://github.com/MSUTeam/MSU"),
            ]
            client = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": {
                        "id": 1,
                        "tag_name": "v1.0.0",
                        "assets": [
                            {
                                "id": 10,
                                "name": "mod_msu-1.0.0.zip",
                                "size": 2,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "browser_download_url": "https://cdn.test/v1.zip",
                            }
                        ],
                    }
                },
                downloads={"https://cdn.test/v1.zip": b"v1"},
            )
            s = um.update_mods(entries, target, client=client, nexus_api_key=None, stream=io.StringIO())
            self.assertEqual(len(s["errors"]), 1)
            self.assertIn("NEXUS_API_KEY", s["errors"][0]["error"])
            self.assertEqual(len(s["downloaded"]), 1)

    def test_github_rate_limit_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mods"
            entry = um.ModEntry("https://github.com/MSUTeam/MSU")
            client = FakeHttpClient(
                json_responses={
                    "https://api.github.com/repos/MSUTeam/MSU/releases/latest": make_http_error(
                        403,
                        "API rate limit exceeded",
                        headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "9999999999"},
                    )
                }
            )
            s = um.update_mods([entry], target, client=client, stream=io.StringIO())
            self.assertEqual(len(s["errors"]), 1)
            self.assertIn("GITHUB_TOKEN", s["errors"][0]["error"])


class CliTests(unittest.TestCase):
    def test_cli_reads_file_and_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "pack"
            list_file = Path(tmp) / "mods.txt"
            list_file.write_text("msu  https://github.com/MSUTeam/MSU\n", encoding="utf-8")

            with mock.patch.object(um, "update_mods", return_value={"errors": []}) as mocked:
                rc = um.main([str(target), str(list_file), "--url", "https://github.com/foo/bar", "--dry-run"])
            self.assertEqual(rc, 0)
            called_entries = mocked.call_args.args[0]
            self.assertEqual(len(called_entries), 2)
            self.assertEqual(called_entries[0].url, "https://github.com/MSUTeam/MSU")
            self.assertEqual(called_entries[1].url, "https://github.com/foo/bar")
            self.assertTrue(mocked.call_args.kwargs["dry_run"])


if __name__ == "__main__":
    unittest.main()

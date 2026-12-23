"""Tests for Minecraft server.properties editing, offline UUIDs, and whitelist management."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from app.mc_config import (
    add_whitelist_entry,
    get_editable_settings,
    offline_uuid,
    read_whitelist,
    remove_whitelist_entry,
    update_server_properties,
    validate_username,
)


class TestMcConfig(unittest.TestCase):
    def test_offline_uuid_is_deterministic_uuid_v3(self) -> None:
        u1 = offline_uuid("Steve")
        u2 = offline_uuid("Steve")
        u3 = offline_uuid("Alex")
        self.assertEqual(u1, u2)
        self.assertNotEqual(u1, u3)
        self.assertEqual(u1[14], "3")

    def test_whitelist_add_dedupe_remove_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            server_dir = Path(td)
            entries = add_whitelist_entry(server_dir, "Garvit_01")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["name"], "Garvit_01")

            # Case-insensitive dedupe
            entries2 = add_whitelist_entry(server_dir, "garvit_01")
            self.assertEqual(len(entries2), 1)

            entries3 = remove_whitelist_entry(server_dir, "Garvit_01")
            self.assertEqual(entries3, [])
            self.assertEqual(read_whitelist(server_dir), [])

            for bad in ("ab", "has space", "bad;cmd", "a" * 17):
                with self.assertRaises(ValueError):
                    validate_username(bad)

    def test_server_properties_update_and_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            server_dir = Path(td)
            (server_dir / "server.properties").write_text(
                "online-mode=true\nwhite-list=true\nview-distance=5\nenable-rcon=false\n",
                encoding="utf-8",
            )
            updated = update_server_properties(
                server_dir,
                {
                    "online-mode": False,
                    "view-distance": 6,
                    "difficulty": "hard",
                },
            )
            self.assertFalse(updated["online-mode"])
            self.assertEqual(updated["view-distance"], 6)
            self.assertEqual(updated["difficulty"], "hard")

            # Non-editable key rejected
            with self.assertRaises(ValueError):
                update_server_properties(server_dir, {"enable-rcon": True})

            # Out-of-range int rejected
            with self.assertRaises(ValueError):
                update_server_properties(server_dir, {"view-distance": 99})

            # Verify existing keys preserved
            raw = (server_dir / "server.properties").read_text(encoding="utf-8")
            self.assertIn("enable-rcon=false", raw)
            self.assertIn("online-mode=false", raw)


if __name__ == "__main__":
    unittest.main()

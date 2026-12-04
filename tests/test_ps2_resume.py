import io
import os
from pathlib import Path
import tempfile
import time
import unittest
import zipfile

from game_room import ps2
from game_room.storage import ensure_ini_default


class EnsureIniTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "PCSX2.ini"

    def test_adds_a_missing_section_and_keeps_the_rest_byte_for_byte(self):
        original = "[UI]\nConfirmShutdown = false\n\n[Hotkeys]\nOpenPauseMenu = SDL-0/Back & SDL-0/Start\n"
        self.path.write_text(original)
        self.assertTrue(ensure_ini_default(self.path, "EmuCore", "SaveStateOnShutdown", "true"))
        text = self.path.read_text()
        self.assertTrue(text.startswith(original))
        self.assertIn("[EmuCore]\nSaveStateOnShutdown = true\n", text)
        self.assertFalse(ensure_ini_default(self.path, "EmuCore", "SaveStateOnShutdown", "true"))

    def test_the_users_own_choice_wins(self):
        self.path.write_text("[EmuCore]\nSaveStateOnShutdown = false\n[EmuCore/GS]\nRenderer = 12\n")
        self.assertFalse(ensure_ini_default(self.path, "EmuCore", "SaveStateOnShutdown", "true"))
        self.assertIn("SaveStateOnShutdown = false", self.path.read_text())

    def test_a_subsection_is_not_the_section(self):
        self.path.write_text("[EmuCore/GS]\nSaveStateOnShutdown = x\n")
        self.assertTrue(ensure_ini_default(self.path, "EmuCore", "SaveStateOnShutdown", "true"))


class Ps2ResumeTests(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.base, self.library = root / "ps2", root / "lib"
        ps2.prepare(self.base, self.library)
        self.disc = self.library / "Monster Hunter (USA).iso"
        self.disc.write_bytes(b"disc")
        self.states = self.base / "PCSX2/sstates"
        self.states.mkdir(parents=True, exist_ok=True)

    def write_state(self, name="SLUS-20896 (12345678).resume.p2s"):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("Screenshot.png", b"\x89PNG fake")
        (self.states / name).write_bytes(buffer.getvalue())
        return self.states / name

    def test_prepare_turns_on_save_state_on_shutdown(self):
        self.assertIn("SaveStateOnShutdown = true", (self.base / "PCSX2/inis/PCSX2.ini").read_text())

    def test_session_links_disc_to_its_new_resume_point_and_launch_uses_it(self):
        started = time.time()
        old = self.write_state("SLES-1 (00000000).resume.p2s")
        os.utime(old, (started - 100, started - 100))  # From an earlier session: not this disc's.
        state = self.write_state()
        self.assertEqual(ps2.remember_resume(self.disc, started, self.base, self.library), state)
        self.assertEqual(ps2.resume_state(self.disc, self.base, self.library), state)
        argv = ps2.command(self.disc, self.base, self.library, state=state)
        self.assertEqual(argv[argv.index("-statefile") + 1], str(state))
        self.assertLess(argv.index("-statefile"), argv.index("--"))
        self.assertEqual(ps2.resume_picture(state, self.base).read_bytes(), b"\x89PNG fake")

    def test_no_new_state_means_no_resume(self):
        self.assertIsNone(ps2.remember_resume(self.disc, time.time() + 60, self.base, self.library))
        self.assertIsNone(ps2.resume_state(self.disc, self.base, self.library))
        self.assertNotIn("-statefile", ps2.command(self.disc, self.base, self.library))

    def test_start_over_keeps_the_old_point(self):
        state = self.write_state()
        ps2.remember_resume(self.disc, time.time() - 5, self.base, self.library)
        kept = ps2.start_over(self.disc, self.base, self.library, now=0)
        self.assertTrue(kept.is_file())
        self.assertFalse(state.exists())
        self.assertIsNone(ps2.resume_state(self.disc, self.base, self.library))

    def test_a_tampered_index_cannot_point_outside_the_state_folder(self):
        (self.base / "resume-index.json").write_text('{"Monster Hunter (USA).iso": "../../etc/passwd.resume.p2s"}')
        self.assertIsNone(ps2.resume_state(self.disc, self.base, self.library))

    def test_damaged_state_has_no_picture(self):
        bad = self.states / "x.resume.p2s"
        bad.write_bytes(b"not a zip")
        self.assertIsNone(ps2.resume_picture(bad, self.base))


if __name__ == "__main__":
    unittest.main()

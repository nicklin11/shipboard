import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import stt

CREDITS = "Субтитры сделал DimaTorzok Редактор субтитров А.Семкин Корректор А.Егорова"


class Credits(unittest.TestCase):
    def test_keep_surrounding_speech(self):
        self.assertEqual(stt._strip_credits(f"Начало. {CREDITS}. Конец."), "Начало. Конец.")
        self.assertEqual(stt._strip_credits("Редактор субтитров: А. Сёмкин,\nкорректор А. Егорова."), "")

    def test_leave_normal_speech_alone(self):
        s = "Редактор субтитров А. Иванов сказал, что субтитры сделал я. Корректор А. Егоров."
        self.assertEqual(stt._strip_credits(s), s)

    def test_only_credits_preserves_clipboard(self):
        with patch.object(stt, "transcribe", return_value=CREDITS), patch.object(stt, "copy_to_clipboard") as copy:
            with self.assertRaisesRegex(RuntimeError, "Nothing recognized"):
                stt._transcribe_copy(Path("test.wav"), language="ru")
            copy.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Wake keywords use the installed Sherpa API without a separate CLI."""
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from shipboard import wake

with tempfile.TemporaryDirectory() as directory:
    wake._WAKE_MODELS_DIR = Path(directory)
    wake._SHERPA_KEYWORDS_FILE = Path(directory) / "keywords.txt"
    wake.WAKEWORD_KEYWORDS = "copy it:record, unknown:paste, ship it:record_send"
    sherpa = Mock()
    sherpa.text2token.side_effect = [[["K", "AA1"]], [], [["SH", "IH1"]], []]
    with patch.dict(sys.modules, sherpa_onnx=sherpa):
        assert wake._ensure_sherpa_keywords()
        assert wake._SHERPA_KEYWORDS_FILE.read_text() == (
            "K AA1 @COPY_IT\nSH IH1 @SHIP_IT\n"
        )
        assert wake._ensure_sherpa_keywords()
        assert sherpa.text2token.call_count == 3

        # A failed regeneration must never associate old tokens with new phrases.
        wake.WAKEWORD_KEYWORDS = "unknown:paste"
        assert not wake._ensure_sherpa_keywords()
        sherpa.text2token.side_effect = [[["AH0"]]]
        assert wake._ensure_sherpa_keywords()
        assert wake._SHERPA_KEYWORDS_FILE.read_text() == "AH0 @UNKNOWN\n"

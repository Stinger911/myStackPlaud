import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audacity_project as a  # noqa: E402


SAMPLE = """rate=48000
format=s16le mono, data from byte 512
mode=two-stream
me=R0021ME.WAV (microphone)
others=R0021OT.WAV (host playback)
me_samples=96000
others_samples=96000
slow_seconds=1
slow_sec=t1 write_ms100 late_ms0 drain_ms200 kib192 me23% ot26% lost0
drop_events_me=1
drop_me=24000,240,9000
drop_events_others=0
"""


class Metadata(unittest.TestCase):
    def test_reads_stream_paths_rate_and_markers(self):
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "R0021.TXT"
            txt.write_text(SAMPLE, encoding="utf-8")
            info = a.read_recording(txt)
            self.assertEqual(info.rate, 48000)
            self.assertEqual(info.me_path, (Path(td) / "R0021ME.WAV").resolve())
            self.assertEqual(info.others_path, (Path(td) / "R0021OT.WAV").resolve())
            labels = a.labels_from_metadata(info)
            self.assertEqual(labels, [
                (0.5, 0.505, "ME dropped 240 samples (peak 9000)"),
                (1.0, 1.0, "SD slow write: write 100 ms, drain 200 ms, lost 0"),
            ])

    def test_rejects_missing_required_stream_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "R0021.TXT"
            txt.write_text("rate=48000\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "me"):
                a.read_recording(txt)

    def test_preserves_repeated_dropouts_and_slow_write_rows(self):
        text = SAMPLE.replace("drop_me=24000,240,9000\n", "drop_me=24000,240,9000\ndrop_me=48000,120,7000\n")
        text = text.replace("slow_sec=t1 write_ms100 late_ms0 drain_ms200 kib192 me23% ot26% lost0\n",
                            "slow_sec=t1 write_ms100 late_ms0 drain_ms200 kib192 me23% ot26% lost0\n"
                            "slow_sec=t2 write_ms200 late_ms0 drain_ms300 kib192 me23% ot26% lost5\n")
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / "R0021.TXT"
            txt.write_text(text, encoding="utf-8")
            labels = a.labels_from_metadata(a.read_recording(txt))
            self.assertEqual(len(labels), 4)


class ProjectOptions(unittest.TestCase):
    def test_output_suffix_tracks_requested_format(self):
        source = Path("/recordings/R0021.TXT")
        self.assertEqual(a.project_path(source, None, "aup3"), Path("/recordings/R0021.aup3"))
        self.assertEqual(a.project_path(source, None, "aup"), Path("/recordings/R0021.aup"))


if __name__ == "__main__":
    unittest.main()

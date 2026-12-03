import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import legacy_tk as app


class StudioTests(unittest.TestCase):
    def test_reference_theme_and_controls(self):
        from tkinter import ttk
        from tkinter_ui import COLORS, ModernSlider, RoundedButton, SegmentedTabs, ToggleSwitch

        with patch.object(app.App, "_load_online_voices"):
            studio = app.App()
        self.addCleanup(studio.destroy)
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        widgets = list(descendants(studio))
        for kind in (ModernSlider, RoundedButton, SegmentedTabs, ToggleSwitch):
            self.assertTrue(any(isinstance(w, kind) for w in widgets))
        self.assertFalse(any(isinstance(w, ttk.Notebook) for w in widgets))
        self.assertEqual(studio.table.cget("style"), "Studio.Treeview")
        for widget in widgets:
            if not isinstance(widget, ttk.Widget) and "background" in widget.keys():
                self.assertIn(widget.cget("background"), COLORS.values())
        for index, control in ((2, studio.ai_provider_combo), (0, studio.voice_combo)):
            studio.inspector_tabs.select(index)
            studio.update_idletasks()
            self.assertTrue(control.winfo_ismapped())
        studio.background_volume.set(0.37)
        self.assertAlmostEqual(studio.background_volume_scale.value, 37)

    def test_caption_and_reading_are_separate(self):
        cue = app.Cue(60.25, 63, "银行", "Bank", "银航[停顿]", "温柔")
        with tempfile.TemporaryDirectory() as folder:
            srt = Path(folder) / "script.srt"
            app.write_srt([cue], srt)
            text = srt.read_text(encoding="utf-8-sig")
            self.assertIn("00:01:00,250", text)
            self.assertIn("银行\nBank", text)
            self.assertNotIn("停顿", text)

    def test_script_history_and_project_roundtrip(self):
        with patch.object(app.App, "_load_online_voices"):
            studio = app.App()
        self.addCleanup(studio.destroy)
        cue = app.Cue(1, 3, "重启", "Restart", "重新启动", "自然", "Ethan", app.TTS_PROVIDER_QWEN)
        studio.cues = [cue]
        studio._refresh_table()
        studio._history_move(False)
        self.assertEqual(studio.cues, [])
        studio._history_move(True)
        self.assertEqual(studio.cues, [cue])
        studio.duck.set(True)
        studio.container.set("MOV")
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / "project.json"
            with patch.object(app.filedialog, "asksaveasfilename", return_value=str(project)):
                studio._save_project()
            data = json.loads(project.read_text(encoding="utf-8"))
            self.assertNotIn("api_key", data["ai"])
            studio.cues.clear()
            studio._open_project(project)
            self.assertEqual(studio.cues, [cue])
            self.assertEqual(studio.container.get(), "MOV")
            self.assertTrue(studio.duck.get())

"""Parse documented and generated command examples without executing a model."""
from __future__ import annotations

import argparse
import importlib
from pathlib import Path
import re
import shlex
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import manage_qc_refinement as refinement
import prepare_channel_recovery as channels


class ParserFound(Exception):
    pass


def capture(parser, *args, **kwargs):
    raise ParserFound(parser)


def commands(markdown):
    for line in re.sub(r"\\\n[ \t]*", " ", markdown).splitlines():
        if re.match(r"^\s*python3? scripts/\w+\.py\b", line):
            argv = shlex.split(line.strip().replace("$OUTPUT_FORMAT", "both"), comments=True)
            yield Path(argv[1]).stem, argv[2:]


class Commands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parsers = {}
        with patch.object(argparse.ArgumentParser, "parse_args", capture):
            for script in (ROOT / "scripts").glob("*.py"):
                module = importlib.import_module(script.stem)
                if hasattr(module, "main"):
                    try:
                        module.main()
                    except ParserFound as found:
                        cls.parsers[script.stem] = found.args[0]

    def parse(self, markdown):
        count = 0
        for name, argv in commands(markdown):
            with self.subTest(name=name, args=argv):
                self.parsers[name].parse_args(argv)
                count += 1
        return count

    def test_examples(self):
        files = [ROOT / "README.md", ROOT / "SKILL.md", *(ROOT / "docs").glob("*.md")]
        for path in files:
            if path.name != "implementation_log.md":
                self.parse(path.read_text(encoding="utf-8"))

    def test_refinement_and_channel_instructions(self):
        root = Path("example work/subtitle_project")
        config = {"paths":{"asr_dir":str(root/"asr"), "zh_srt_dir":str(root/"zh"), "final_dir":"private-target"},
                  "notes":["private-note"], "models":{"qc_model":"q"}}
        context = refinement.render_context_profile(config, mode="auto", focus="", user_guidance="")
        self.assertNotIn("private-note", context)
        self.assertNotIn("private-target", context)
        manifest = refinement.build_manifest(config, root/"qc_refinement/round_01", mode="auto", focus="", user_guidance="")
        markdown = refinement.render_next_steps(manifest)
        self.assertIn("validate_qc_closure.py", markdown)
        self.assertEqual(markdown.count("--closure-report"), 2)
        self.assertGreaterEqual(self.parse(markdown), 5)
        manifest = channels.build_manifest(Path("track.wav"), root/"channel_recovery/track", [], dry_run=True)
        self.assertEqual(self.parse(channels.render_review(manifest)), 2)


if __name__ == "__main__":
    unittest.main()

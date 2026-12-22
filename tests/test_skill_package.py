"""Exercise an isolated release with the same offline CLI fixture as the source tree."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


class Package(unittest.TestCase):
    def test_offline_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            src = base / "src"
            for directory in ("scripts", "data", "agents", "docs", "references", "tools"):
                shutil.copytree(ROOT / directory, src / directory, ignore=shutil.ignore_patterns(
                    "implementation_log.md", "__pycache__", "reviews", "*.local.json"))
            shutil.copy2(ROOT / "SKILL.md", src / "SKILL.md")
            env = dict(os.environ, ASMR_SUBTITLE_LEARNING_DIR=str(base / "user"),
                       ASMR_SUBTITLE_ASR_DIR=str(base / "asr"), PYTHONDONTWRITEBYTECODE="1")
            env["PYTHONPATH"] = os.pathsep.join(str(Path(p).resolve()) for p in env.get("PYTHONPATH", "").split(os.pathsep)
                                               if p and Path(p).resolve() not in (ROOT, ROOT / "tests", ROOT / "scripts"))

            def run(cwd, *args):
                result = subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return result.stdout

            run(src, "tools/build_skill.py")
            name = "asmr-subtitle-translator"
            with ZipFile(src / "dist" / (name + ".zip")) as archive:
                archive.extractall(base)
            root = base / name
            manifest = json.loads((root / "manifest.json").read_text())
            self.assertEqual({p.name for p in (src / "scripts").glob("*.py")},
                             {p.name for p in (root / "scripts").glob("*.py")})
            for key, checksum in manifest["sha256"].items():
                self.assertEqual(hashlib.sha256((root / key).read_bytes()).hexdigest(), checksum)
                self.assertNotRegex(key, r"implementation_log|project-lessons|\.local\.json|learning/|\.sqlite")
            run(src, "tools/build_skill.py", "--verify", str(root))
            run(root, "scripts/asmr_subtitle.py", "--help")
            self.assertFalse(json.loads(run(root, "scripts/asmr_subtitle.py", "memory", "status", "."))["pending"])
            tests = root / "tests"
            tests.mkdir()
            for name in ("test_pipeline.py", "test_video.py"):
                shutil.copy2(ROOT / "tests" / name, tests / name)
            run(tests, "-m", "unittest", "test_pipeline.Workflow.test_cli_workflow",
                "test_video.VideoWorkflow.test_single_video_cli_through_translation_and_export")

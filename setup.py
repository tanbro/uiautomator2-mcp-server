import subprocess
import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithAssets(build_py):
    def run(self):
        script = Path(__file__).parent / "scripts" / "fetch_scrcpy_server.py"
        subprocess.check_call([sys.executable, str(script)])
        super().run()


setup(
    cmdclass={"build_py": BuildWithAssets},
)

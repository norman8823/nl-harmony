"""Package docs/troubleshooting.md for Companion's Setup help link.

The canonical guide stays in docs/; package data cannot reach outside the
package, so sdists include that one file and the build copies it into
harmony/docs/.
"""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.egg_info import egg_info

GUIDE = "docs/troubleshooting.md"


class BuildWithHelp(build_py):
    def run(self):
        super().run()
        source = Path(GUIDE)
        if not source.is_file():
            raise FileNotFoundError(f"troubleshooting guide missing: {source.resolve()}")
        target = Path(self.build_lib) / "harmony" / "docs"
        self.mkpath(str(target))
        self.copy_file(str(source), str(target / source.name))


class EggInfoWithHelp(egg_info):
    # setuptools' sdist archives egg_info's file list, not sdist.add_defaults().
    def find_sources(self):
        super().find_sources()
        if GUIDE not in self.filelist.files:
            self.filelist.append(GUIDE)


setup(cmdclass={"build_py": BuildWithHelp, "egg_info": EggInfoWithHelp})

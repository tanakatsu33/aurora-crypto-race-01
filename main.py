import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pathlib import Path
import shutil


def main():
    source = Path(__file__).resolve().parent / "PREDICTED.json"
    output = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    output.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output / "PREDICTED.json")


if __name__ == "__main__":
    main()

import argparse
import sys
import os

from .extractor import extract, detect_python_version, VersionMismatchError


def main():
    parser = argparse.ArgumentParser(
        prog="depyinstaller",
        description="Extract PyInstaller-packed executables to .pyc files",
    )
    parser.add_argument(
        "-F", "--file",
        required=True,
        help="path to the PyInstaller-packed executable",
    )
    parser.add_argument(
        "-n", "--output",
        required=True,
        help="output directory name for extracted files",
    )
    args = parser.parse_args()

    exe_path = args.file
    output_dir = args.output

    if not os.path.isfile(exe_path):
        print("[!] Error: file not found: {0}".format(exe_path))
        sys.exit(1)

    try:
        extract(exe_path, output_dir)
    except VersionMismatchError as e:
        print("[!] {0}".format(e))
        print("")
        print("[*] To fix this, install and run depyinstaller with Python {0}.{1}:".format(
            e.expected_major, e.expected_minor
        ))
        print("      pip install depyinstaller  # using Python {0}.{1}".format(
            e.expected_major, e.expected_minor
        ))
        print("      python -m depyinstaller -F {0} -n {1}".format(exe_path, output_dir))
        sys.exit(2)
    except RuntimeError as e:
        print("[!] {0}".format(e))
        sys.exit(1)

    print("[+] Extraction complete: {0}".format(output_dir))


if __name__ == "__main__":
    main()

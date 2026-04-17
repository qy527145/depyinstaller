import os
import sys
import dis
import shutil
import struct
import marshal
import tempfile
import zlib
import io

from .pyinstxtractor import PyInstArchive


_PYINSTALLER_BOOTSTRAP_PREFIXES = (
    "pyiboot", "pyimod", "pyi_rth_",
)

_STDLIB_MODULE_NAMES = None

# Comprehensive stdlib top-level names for Python 3.6-3.9
# (3.10+ has sys.stdlib_module_names)
_STDLIB_KNOWN = frozenset({
    "__future__", "abc", "aifc", "argparse", "array", "ast", "asynchat",
    "asyncio", "asyncore", "atexit", "audioop", "base64", "bdb", "binascii",
    "binhex", "bisect", "builtins", "bz2", "cProfile", "calendar", "cgi",
    "cgitb", "chunk", "cmath", "cmd", "code", "codecs", "codeop",
    "collections", "colorsys", "compileall", "concurrent", "configparser",
    "contextlib", "contextvars", "copy", "copyreg", "crypt", "csv",
    "ctypes", "curses", "dataclasses", "datetime", "dbm", "decimal",
    "difflib", "dis", "distutils", "doctest", "dummy_threading", "email",
    "encodings", "enum", "errno", "faulthandler", "filecmp", "fileinput",
    "fnmatch", "formatter", "fractions", "ftplib", "functools", "gc",
    "genericpath", "getopt", "getpass", "gettext", "glob", "gzip",
    "hashlib", "heapq", "hmac", "html", "http", "idlelib", "imaplib",
    "imghdr", "imp", "importlib", "inspect", "io", "ipaddress", "itertools",
    "json", "keyword", "lib2to3", "linecache", "locale", "logging", "lzma",
    "macpath", "mailbox", "mailcap", "marshal", "math", "mimetypes", "mmap",
    "modulefinder", "msilib", "msvcrt", "multiprocessing", "netrc",
    "nntplib", "nt", "ntpath", "nturl2path", "numbers", "opcode",
    "operator", "optparse", "os", "parser", "pathlib", "pdb", "pickle",
    "pickletools", "pipes", "pkgutil", "platform", "plistlib", "poplib",
    "posixpath", "pprint", "profile", "pstats", "pty", "py_compile",
    "pyclbr", "pydoc", "pydoc_data", "pyexpat", "queue", "quopri",
    "random", "re", "reprlib", "rlcompleter", "runpy", "sched", "secrets",
    "select", "selectors", "shelve", "shlex", "shutil", "signal", "site",
    "smtpd", "smtplib", "sndhdr", "socket", "socketserver", "sqlite3",
    "sre_compile", "sre_constants", "sre_parse", "ssl", "stat",
    "statistics", "string", "stringprep", "struct", "subprocess", "sunau",
    "symbol", "symtable", "sys", "sysconfig", "tabnanny", "tarfile",
    "telnetlib", "tempfile", "test", "textwrap", "this", "threading",
    "time", "timeit", "tkinter", "token", "tokenize", "trace", "traceback",
    "tracemalloc", "tty", "turtle", "turtledemo", "types", "typing",
    "unicodedata", "unittest", "urllib", "uu", "uuid", "venv", "warnings",
    "wave", "weakref", "webbrowser", "winreg", "winsound", "wsgiref",
    "xdrlib", "xml", "xmlrpc", "xxsubtype", "zipapp", "zipfile",
    "zipimport", "zlib",
    # 3.8+
    "annotationlib", "compression",
    # 3.9+
    "graphlib", "zoneinfo",
    # internal but sometimes in PYZ
    "_thread", "_io", "_signal", "_weakref", "_abc", "_ast",
    "_bootlocale", "_collections_abc", "_compat_pickle", "_compression",
    "_dummy_thread", "_markupbase", "_opcode", "_osx_support",
    "_py_abc", "_pydecimal", "_pyio", "_sitebuiltins", "_strptime",
    "_threading_local", "_weakrefset",
})


def _get_stdlib_modules():
    global _STDLIB_MODULE_NAMES
    if _STDLIB_MODULE_NAMES is not None:
        return _STDLIB_MODULE_NAMES

    if hasattr(sys, "stdlib_module_names"):
        _STDLIB_MODULE_NAMES = sys.stdlib_module_names | _STDLIB_KNOWN
    else:
        _STDLIB_MODULE_NAMES = _STDLIB_KNOWN

    return _STDLIB_MODULE_NAMES


def _is_stdlib_or_internal(module_name):
    top_level = module_name.split(".")[0]

    for prefix in _PYINSTALLER_BOOTSTRAP_PREFIXES:
        if top_level.startswith(prefix):
            return True

    if top_level.startswith("_"):
        return True

    stdlib = _get_stdlib_modules()
    return top_level in stdlib


def _collect_third_party_tops(toc_list):
    """Dynamically detect third-party packages from archive metadata.

    Two signals in the CArchive TOC identify third-party packages:
    1. Binary extensions (type 'b'): .pyd/.so/.dll files under a package dir
    2. Distribution metadata (type 'x'): .dist-info or .egg-info directories
    """
    third_party = set()

    for entry in toc_list:
        if entry.typeCmprsData == b"b":
            parts = entry.name.replace("\\", "/").split("/")
            if len(parts) >= 2:
                top = parts[0]
                if not top.startswith("_") and "." not in top:
                    third_party.add(top)

        elif entry.typeCmprsData == b"x":
            name = entry.name.replace("\\", "/")
            for part in name.split("/"):
                if ".dist-info" in part or ".egg-info" in part:
                    pkg = part.split("-")[0]
                    pkg_normalized = pkg.replace("-", "_").replace(".", "_")
                    third_party.add(pkg_normalized)

    return third_party


def _read_pyc_code(pyc_path, pymaj, pymin):
    with open(pyc_path, "rb") as f:
        f.read(4)  # magic
        if pymaj >= 3 and pymin >= 7:
            f.read(4)  # flags
            f.read(8)  # timestamp + size
        else:
            f.read(4)  # timestamp
            if pymaj >= 3 and pymin >= 3:
                f.read(4)  # size
        return marshal.load(f)


def _get_imports_from_code(code):
    imports = set()
    try:
        for instr in dis.get_instructions(code):
            if instr.opname == "IMPORT_NAME" and instr.argval:
                imports.add(str(instr.argval))
    except Exception:
        pass
    for const in code.co_consts:
        if hasattr(const, "co_code"):
            imports |= _get_imports_from_code(const)
    return imports


def _trace_user_modules(
    entry_pycs, pyz_dir, pyz_module_names, archive_third_party, pymaj, pymin
):
    pyz_top_levels = set()
    for name in pyz_module_names:
        pyz_top_levels.add(name.split(".")[0])

    excluded_tops = set()
    for top in pyz_top_levels:
        if _is_stdlib_or_internal(top):
            excluded_tops.add(top)
        elif top in archive_third_party:
            excluded_tops.add(top)

    # PYZ top-levels not yet classified: could be user code or pure-Python
    # third-party packages (no binary extensions, no dist-info).
    # We use import tracing from entry points to identify user code among these.
    user_modules = set()
    visited = set()
    queue = []

    for pyc_path in entry_pycs:
        if not os.path.isfile(pyc_path):
            continue
        try:
            code = _read_pyc_code(pyc_path, pymaj, pymin)
            imports = _get_imports_from_code(code)
            for imp in imports:
                top = imp.split(".")[0]
                if top not in excluded_tops and top in pyz_top_levels:
                    queue.append(top)
        except Exception:
            pass

    while queue:
        top = queue.pop()
        if top in visited:
            continue
        visited.add(top)

        for mod_name in pyz_module_names:
            if mod_name == top or mod_name.startswith(top + "."):
                user_modules.add(mod_name)

        for mod_name in list(user_modules):
            mod_path = mod_name.replace(".", os.sep)
            for candidate in (
                os.path.join(pyz_dir, mod_path + ".pyc"),
                os.path.join(pyz_dir, mod_path, "__init__.pyc"),
            ):
                if not os.path.isfile(candidate):
                    continue
                try:
                    code = _read_pyc_code(candidate, pymaj, pymin)
                    imports = _get_imports_from_code(code)
                    for imp in imports:
                        imp_top = imp.split(".")[0]
                        if (
                            imp_top not in visited
                            and imp_top not in excluded_tops
                            and imp_top in pyz_top_levels
                        ):
                            queue.append(imp_top)
                except Exception:
                    pass

    return user_modules


def _parse_pyz_toc(toc_list, fPtr):
    for entry in toc_list:
        if entry.typeCmprsData not in (b"z", b"Z"):
            continue

        fPtr.seek(entry.position, os.SEEK_SET)
        data = fPtr.read(entry.cmprsdDataSize)
        if entry.cmprsFlag == 1:
            data = zlib.decompress(data)

        if data[:4] != b"PYZ\0":
            continue

        toc_position = struct.unpack("!i", data[8:12])[0]

        f = io.BytesIO(data)
        f.seek(toc_position)
        try:
            toc = marshal.load(f)
        except Exception:
            continue

        if isinstance(toc, list):
            toc = dict(toc)

        modules = {}
        for key in toc.keys():
            name = key
            try:
                name = name.decode("utf-8")
            except (AttributeError, UnicodeDecodeError):
                pass
            ispkg = toc[key][0]
            modules[name] = ispkg

        return modules

    return {}


def detect_python_version(exe_path):
    arch = PyInstArchive(exe_path)
    if not arch.open():
        raise RuntimeError("Could not open {0}".format(exe_path))
    try:
        if not arch.checkFile():
            raise RuntimeError("Not a valid PyInstaller archive: {0}".format(exe_path))
        if not arch.getCArchiveInfo():
            raise RuntimeError("Could not read archive info from {0}".format(exe_path))
        return (arch.pymaj, arch.pymin)
    finally:
        arch.close()


def _get_user_entry_points(toc_list):
    names = []
    for entry in toc_list:
        if entry.typeCmprsData != b"s":
            continue
        skip = False
        for prefix in _PYINSTALLER_BOOTSTRAP_PREFIXES:
            if entry.name.startswith(prefix):
                skip = True
                break
        if not skip:
            names.append(entry.name)
    return names


def extract(exe_path, output_dir):
    exe_path = os.path.abspath(exe_path)
    output_dir = os.path.abspath(output_dir)

    if os.path.exists(output_dir):
        raise RuntimeError("Output directory already exists: {0}".format(output_dir))

    pymaj, pymin = detect_python_version(exe_path)

    if pymaj != sys.version_info.major or pymin != sys.version_info.minor:
        raise VersionMismatchError(pymaj, pymin)

    orig_cwd = os.getcwd()
    work_dir = tempfile.mkdtemp()
    try:
        os.chdir(work_dir)

        arch = PyInstArchive(exe_path)
        if not arch.open():
            raise RuntimeError("Could not open {0}".format(exe_path))
        try:
            if not arch.checkFile():
                raise RuntimeError("Not a valid PyInstaller archive")
            if not arch.getCArchiveInfo():
                raise RuntimeError("Could not read archive info")
            arch.parseTOC()

            entry_points = _get_user_entry_points(arch.tocList)
            pyz_modules = _parse_pyz_toc(arch.tocList, arch.fPtr)
            archive_third_party = _collect_third_party_tops(arch.tocList)

            arch.extractFiles()
        finally:
            arch.close()

        os.chdir(orig_cwd)

        extracted_name = os.path.basename(exe_path) + "_extracted"
        extracted_path = os.path.join(work_dir, extracted_name)

        pyz_dirs = []
        for entry in os.listdir(extracted_path):
            if entry.endswith(".pyz_extracted") and os.path.isdir(
                os.path.join(extracted_path, entry)
            ):
                pyz_dirs.append(os.path.join(extracted_path, entry))

        entry_pyc_paths = []
        for name in entry_points:
            p = os.path.join(extracted_path, name + ".pyc")
            entry_pyc_paths.append(p)

        if pyz_dirs and pyz_modules:
            user_mod_names = _trace_user_modules(
                entry_pyc_paths, pyz_dirs[0],
                set(pyz_modules.keys()), archive_third_party,
                pymaj, pymin,
            )
        else:
            user_mod_names = set()

        os.makedirs(output_dir)

        for name in entry_points:
            src = os.path.join(extracted_path, name + ".pyc")
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(output_dir, name + ".pyc"))

        for mod_name in user_mod_names:
            ispkg = pyz_modules.get(mod_name, 0)
            mod_path = mod_name.replace(".", os.sep)

            if ispkg == 1:
                src_file = os.path.join(
                    pyz_dirs[0], mod_path, "__init__.pyc"
                ) if pyz_dirs else None
            else:
                src_file = os.path.join(
                    pyz_dirs[0], mod_path + ".pyc"
                ) if pyz_dirs else None

            if src_file and os.path.isfile(src_file):
                dst_file = os.path.join(output_dir, os.path.relpath(src_file, pyz_dirs[0]))
                dst_dir = os.path.dirname(dst_file)
                if not os.path.exists(dst_dir):
                    os.makedirs(dst_dir)
                shutil.copy2(src_file, dst_file)

    finally:
        os.chdir(orig_cwd)
        if os.path.exists(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


class VersionMismatchError(Exception):
    def __init__(self, expected_major, expected_minor):
        self.expected_major = expected_major
        self.expected_minor = expected_minor
        super(VersionMismatchError, self).__init__(
            "Python version mismatch: this exe requires Python {0}.{1}, "
            "but you are running Python {2}.{3}".format(
                expected_major, expected_minor,
                sys.version_info.major, sys.version_info.minor
            )
        )

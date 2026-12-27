"""Remove only unused Qt modules discovered by the PyInstaller Qt hooks."""
from pathlib import Path, PurePosixPath


_OPTIONAL_TREES = (
    ("qml", "qtcharts"),
    ("qml", "qtdatavisualization"),
    ("qml", "qtgraphs"),
    ("qml", "qtgraphs2d"),
    ("qml", "qtquick", "timeline"),
    ("qml", "qtquick", "virtualkeyboard"),
    ("qml", "qtquick3d"),
    ("plugins", "qmltooling"),
)
_OPTIONAL_DLL_PREFIXES = (
    "qt6charts", "qt6datavisualization", "qt6graphs",
    "qt6quick3d", "qt6quicktimeline", "qt6virtualkeyboard", "qtvirtualkeyboard",
)


def should_prune(name):
    parts = PurePosixPath(name.replace("\\", "/").casefold()).parts
    if not parts:
        return False
    # Current PyInstaller puts Qt 6.x DLLs directly in _internal.
    if len(parts) == 1:
        return parts[0].endswith(".dll") and parts[0].startswith(_OPTIONAL_DLL_PREFIXES)
    if parts[0] != "pyside6":
        return False
    relative = parts[1:]
    if not relative:
        return False
    return (
        any(relative[:len(tree)] == tree for tree in _OPTIONAL_TREES)
        or "virtualkeyboard" in relative[-1]
        or (len(relative) == 1 and relative[-1].endswith(".dll")
            and relative[-1].startswith(_OPTIONAL_DLL_PREFIXES))
    )


def prune_qt(binaries, datas):
    """Fail the build if a retained Qt binary needs any DLL we removed."""
    import pefile

    retained = [entry for entry in binaries if not should_prune(entry[0])]
    removed = {PurePosixPath(entry[0].replace("\\", "/")).name.casefold()
               for entry in binaries if should_prune(entry[0])}
    if removed:
        tables = ("IMAGE_DIRECTORY_ENTRY_IMPORT", "IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT")
        for name, filename, _ in retained:
            parts = PurePosixPath(name.replace("\\", "/").casefold()).parts
            if Path(filename).suffix.casefold() not in {".dll", ".pyd", ".exe"}:
                continue
            with pefile.PE(filename, fast_load=True) as image:
                image.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY[table] for table in tables])
                imports = {entry.dll.decode("ascii").casefold()
                           for attr in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT")
                           for entry in getattr(image, attr, ())}
            if conflict := imports & removed:
                raise SystemExit(f"Required Qt binary {name} imports pruned DLLs: {', '.join(sorted(conflict))}")
    return retained, [entry for entry in datas if not should_prune(entry[0])]

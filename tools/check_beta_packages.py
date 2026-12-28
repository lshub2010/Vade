"""Read scalar metadata from numbered candidate distributions, without installation or extraction."""
from email.parser import BytesParser
import re
import tarfile
import zipfile


def require(ok):
    if not ok:
        raise ValueError("invalid numbered Python distribution or metadata")


def inspect_python_packages(root, sdk, module_version, modules):
    expected = [(name + "-module", module_version) for name in sorted(modules)] + [("vade-sdk", sdk)]
    for project, version in expected:
        stem = project.replace("-", "_") + "-" + version
        wheel = root / (stem + "-py3-none-any.whl")
        sdist = root / (stem + ".tar.gz")
        require(all(p.is_file() and not p.is_symlink() and 0 < p.stat().st_size <= 8 * 1024**2
                    for p in (wheel, sdist)))

        # Do not trust the outer asset name as evidence of package identity.
        with zipfile.ZipFile(wheel) as z:
            entries = z.infolist()
            require(len(entries) <= 2048 and len(set(z.namelist())) == len(entries))
            metas = [e for e in entries if e.orig_filename.endswith(".dist-info/METADATA")]
            require(len(metas) == 1 and metas[0].orig_filename == stem + ".dist-info/METADATA"
                    and 0 < metas[0].file_size <= 256 * 1024 and metas[0].compress_type in (0, 8))
            with z.open(metas[0]) as stream:
                w = stream.read(256 * 1024 + 1)
            require(len(w) == metas[0].file_size)

        s = None
        # Stream, never extract. Bound both item count and declared payload.
        count = size = 0
        with tarfile.open(sdist, "r|gz") as tar:
            for e in tar:
                count += 1
                size += e.size
                require(count <= 2048 and size <= 32 * 1024**2 and (e.isdir() or e.isfile())
                        and (e.name == stem or e.name.startswith(stem + "/"))
                        and all(x not in ("", ".", "..") for x in e.name.split("/")))
                if e.name == stem + "/PKG-INFO":
                    require(s is None and e.isfile() and 0 < e.size <= 256 * 1024)
                    s = tar.extractfile(e).read(e.size + 1)
                    require(len(s) == e.size)
        require(s is not None)
        for raw in (w, s):
            msg = BytesParser().parsebytes(raw, headersonly=True)
            require(not msg.defects and msg.get_all("Name") == [project] and msg.get_all("Version") == [version])
            requires = [re.sub(r"\s+", "", r).replace("'", '"') for r in msg.get_all("Requires-Dist", [])]
            deps = (['cryptography>=42;extra=="core"', 'websockets>=13;extra=="core"']
                    if project == "vade-sdk" else [f"vade-sdk=={sdk}", 'vade-sdk[core];extra=="core"'])
            if project == "model-module":
                deps += ['pytest>=8;extra=="test"', 'pytest-asyncio>=0.23;extra=="test"']
            require(sorted(requires) == sorted(deps))

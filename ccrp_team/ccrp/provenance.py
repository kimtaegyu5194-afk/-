"""Content identity for experiment implementations, independent of display versions."""
import hashlib
from pathlib import Path
import zipfile

VERSION = "1.12.1"


def source_hashes(package=None):
    package = Path(package) if package is not None else Path(__file__).parent
    if package.is_dir():
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(package.glob("*.py"))}
    # zipapps expose __file__ as archive.pyz/ccrp/provenance.py.
    archive = package.parent
    with zipfile.ZipFile(archive) as stream:
        return {Path(name).name: hashlib.sha256(stream.read(name)).hexdigest()
                for name in sorted(stream.namelist())
                if name.startswith("ccrp/") and name.endswith(".py") and name.count("/")==1}


def capture(desktop_version="unknown", package=None):
    files = source_hashes(package)
    digest = hashlib.sha256()
    for name, value in sorted(files.items()):
        digest.update(name.encode("utf-8")+b"\0"+bytes.fromhex(value))
    return {"schema":1, "ccrp_version":VERSION, "desktop_version":desktop_version,
            "source_sha256":digest.hexdigest(), "files":files}


def ensure_unchanged(implementation):
    if capture()["source_sha256"] != implementation["source_sha256"]:
        raise RuntimeError("CCRP implementation changed during this job; start a new experiment")


def archive_snapshot(destination,implementation):
    """Keep the actual source bytes alongside raw data, including from zipapps."""
    package=Path(__file__).parent
    if package.is_dir():
        sources={p.name:p.read_bytes() for p in sorted(package.glob('*.py'))}
    else:
        with zipfile.ZipFile(package.parent) as stream:
            sources={Path(name).name:stream.read(name) for name in stream.namelist()
                     if name.startswith('ccrp/') and name.endswith('.py') and name.count('/')==1}
    hashes={name:hashlib.sha256(data).hexdigest() for name,data in sources.items()}
    if hashes!=implementation['files']:raise RuntimeError('source archive does not match experiment implementation')
    import json
    sources={'ccrp/'+name:data for name,data in sources.items()}
    sources['__main__.py']=b'from ccrp.cli import main\nraise SystemExit(main())\n'
    sources['implementation.json']=json.dumps(implementation,sort_keys=True).encode('utf-8')
    with zipfile.ZipFile(destination,'x',compression=zipfile.ZIP_DEFLATED) as archive:
        for name,data in sorted(sources.items()):
            info=zipfile.ZipInfo(name,date_time=(1980,1,1,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED
            archive.writestr(info,data)

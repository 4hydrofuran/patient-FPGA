"""Package the offline board runner and its local Python modules for disconnected use."""
import argparse
import os
from pathlib import Path
import tempfile
import zipfile


MODULES = ("run_offline", "offline_sessions", "quality_batch", "worker_observation", "stability_sample",
           "replay_one", "verify_linear_batches", "expected_linear_calls")


def package(destination):
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as f:
        staged=Path(f.name)
    try:
        with zipfile.ZipFile(staged, "w") as archive:
            lease=Path(__file__).resolve().parents[2]/"platform/a1"
            files=[Path(__file__).with_name(name+".py") for name in MODULES]
            for path in [*files,lease/"lease.py",lease/"record.py"]:
                entry=zipfile.ZipInfo("__main__.py" if path.stem=="run_offline" else path.name)
                archive.writestr(entry,path.read_bytes(),compress_type=zipfile.ZIP_DEFLATED)
        staged.chmod(0o644)
        os.link(staged,destination)
    finally:
        staged.unlink()


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination",type=Path)
    package(parser.parse_args().destination)

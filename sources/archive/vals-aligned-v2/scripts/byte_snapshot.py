import hashlib
from pathlib import Path


def verify_workspace(workspace_dir, expected):
    workspace_dir = Path(workspace_dir)
    actual = {}
    for file in workspace_dir.rglob("*"):
        if file.is_symlink():
            raise RuntimeError("Unreviewed symlink in restored workspace")
        if file.is_file():
            relative = str(file.relative_to(workspace_dir))
            actual[relative] = hashlib.sha256(file.read_bytes()).hexdigest()
    if actual != expected:
        differences = {
            "missing": sorted(set(expected) - set(actual)),
            "unexpected": sorted(set(actual) - set(expected)),
            "changed": sorted(path for path in set(actual) & set(expected) if actual[path] != expected[path]),
        }
        raise RuntimeError("Restored workspace differs from checkpoint: " + str(differences)[:4000])
    return actual


def restore_bytes(snapshot_root, destination):
    import json
    import shutil

    snapshot_root, destination = Path(snapshot_root), Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    for file in snapshot_root.rglob("*"):
        if file.is_file():
            relative = file.relative_to(snapshot_root)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, target)
    rows = json.loads((snapshot_root / "manifest.json").read_text())
    for entry in rows:
        if (destination / entry["path"]).read_bytes() != (snapshot_root / "contents" / entry["sha256"]).read_bytes():
            raise RuntimeError("Snapshot bytes do not match the declared digest")
    return verify_workspace(destination, {row["path"]: row["sha256"] for row in rows})

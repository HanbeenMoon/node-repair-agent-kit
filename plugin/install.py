"""Per-user install with immutable rollback copies and conservative uninstall."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
SKILL = Path("skills/nrk-node-repair/SKILL.md")


def digest(blob):
    return hashlib.sha256(blob).hexdigest() if blob is not None else None


def read(path):
    if path.is_symlink() or not path.resolve().is_relative_to(HOME.resolve()):
        raise SystemExit(f"unsafe destination: {path}")
    return path.read_bytes() if path.exists() else None


def targets(tool):
    if tool in ("claude", "gemini"):
        if tool == "claude":
            dest = HOME / ".local/share/nrk/claude"
            files = [".claude-plugin/plugin.json", ".mcp.json"]
        else:
            dest = HOME / ".gemini/extensions/node-repair-kit"
            files = ["gemini-extension.json"]
        if dest.exists() and any(dest.iterdir()):
            raise SystemExit(f"existing package: {dest}")
        for name in [*files, SKILL]:
            yield dest / name, None, (ROOT / name).read_bytes()
        return
    if tool == "codex":
        path = Path(os.environ.get("CODEX_HOME", HOME / ".codex")) / "config.toml"
        before = read(path)
        extra = (ROOT / "codex.toml").read_bytes()
        after = (before or b"") + (b"\n" if before else b"") + extra
        tomllib.loads(after.decode())  # duplicate tables and invalid merges fail closed
        yield path, before, after
        yield HOME / ".agents" / SKILL, None, (ROOT / SKILL).read_bytes()
    else:
        path = HOME / ".cursor/mcp.json"
        before = read(path)
        config = json.loads(before if before is not None else b"{}")
        servers = config.setdefault("mcpServers", {})
        if "nrk" in servers:
            raise SystemExit("existing Cursor nrk server")
        servers.update(json.loads((ROOT / "mcp.json").read_bytes())["mcpServers"])
        yield path, before, (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode()


def replace(path, before, after, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    if after is None:
        if read(path) != before:
            raise SystemExit(f"changed: {path}")
        path.unlink()
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(after)
    tmp = Path(out.name)
    try:
        tmp.chmod(mode)
        if read(path) != before:
            raise SystemExit(f"changed: {path}")
        if before is None:
            os.link(tmp, path)
        else:
            tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "uninstall"])
    parser.add_argument("--for", dest="tool", required=True, choices=["claude", "codex", "gemini", "cursor"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    state = HOME / ".local/state/nrk" / args.tool
    receipt = state / "installed.json"
    saved = read(receipt)
    uninstall = args.action == "uninstall"
    if uninstall != (saved is not None):
        raise SystemExit("already installed" if saved else "no installation receipt")
    changes = []
    if uninstall:
        for row in json.loads(saved):
            path = Path(row["path"])
            before = read(path)
            after = read(Path(row["backup"])) if row["backup"] else None
            if digest(before) != row["installed"] or digest(after) != row["original"]:
                raise SystemExit(f"modified since installation, preserving: {path}")
            changes.append((path, before, after, row["mode"]))
    else:
        for path, before, after in targets(args.tool):
            if read(path) != before:
                raise SystemExit(f"conflict: {path}")
            mode = stat.S_IMODE(path.stat().st_mode) if before is not None else 0o600
            changes.append((path, before, after, mode))
    for path, before, after, mode in changes:
        verb = "remove" if after is None else "create" if before is None else "restore" if uninstall else "backup + merge"
        print(verb, path, digest(before), "->", digest(after))
        if before is not None and not uninstall:
            print((ROOT / ("codex.toml" if args.tool == "codex" else "mcp.json")).read_text())
    print("receipt", receipt)
    if args.dry_run:
        return
    state.mkdir(parents=True, exist_ok=True)
    if not uninstall:
        records = []
        for path, before, after, mode in changes:
            backup = None
            if before is not None:
                with tempfile.NamedTemporaryFile(dir=state, delete=False, prefix="backup-") as out:
                    out.write(before)
                    backup = out.name
                if read(Path(backup)) != before:
                    raise SystemExit("backup verification failed")
                print("backup", backup)
            records.append(dict(path=str(path), mode=mode, backup=backup,
                                original=digest(before), installed=digest(after)))
    done = []
    try:
        for change in changes:
            replace(*change)
            done.append(change)
        replace(receipt, saved, None if uninstall else json.dumps(records).encode(), 0o600)
    except BaseException:
        for path, before, after, mode in reversed(done):
            replace(path, after, before, mode)
        raise
    if uninstall and args.tool in ("gemini", "claude"):
        package = changes[0][0].parent
        if args.tool == "claude":
            package = package.parent
        for directory in (package / SKILL.parent, package / "skills", package / ".claude-plugin", package):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()


if __name__ == "__main__":
    main()

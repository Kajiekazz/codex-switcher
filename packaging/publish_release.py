"""Publish verified binaries before their signed index. Runs on the release runner only."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from codex_switcher import __version__
from codex_switcher.update_download import _open
from codex_switcher.update_release import (
    API, MANIFEST, MAX_MANIFEST, REPO, SITE, identifier, order, verified_manifest, verify_package,
)


def api(method, path, *, data=None, file=None):
    # The job token only goes to these two fixed endpoints. Never forward it
    # to asset download redirects or a URL taken from release metadata.
    host = "uploads.github.com" if file else "api.github.com"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "CodexSwitcher-release",
               "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"]}
    if file:
        headers["Content-Type"] = "application/octet-stream"
        body = file.read_bytes()
    elif data is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    else:
        body = None
    conn = http.client.HTTPSConnection(host, timeout=180)
    try:
        conn.request(method, f"/repos/{REPO}/{path}", body, headers)
        response = conn.getresponse()
        payload = response.read()
        if response.status not in (200, 201, 204):
            raise RuntimeError(f"Release API {method} {path}: HTTP {response.status}")
        return json.loads(payload) if payload else None
    finally:
        conn.close()


def check_asset(row, path):
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    if row["state"] != "uploaded" or row["size"] != path.stat().st_size or row.get("digest") != digest:
        raise ValueError(f"GitHub did not confirm {path.name}")


def upload(release, paths, suffix):
    """Stage & verify all four files before uploading the index. Restore
    previous public names on a failed promotion, keeping the tag untouched."""
    existing = {a["name"]: a for a in release["assets"]}
    endpoint = "releases/" + str(release["id"])
    staged, renamed = [], []

    def rename(asset_id, name):
        row = api("PATCH", f"releases/assets/{asset_id}", data={"name":name})
        if row["name"] != name:
            raise ValueError("Unexpected release asset name")

    try:
        for path in paths:
            name = path.name + ".new-" + suffix
            row = api("POST", endpoint + "/assets?name=" + quote(name), file=path)
            staged.append((path, row["id"]))
            check_asset(api("GET", f"releases/assets/{row['id']}"), path)
        for path, asset_id in staged:
            old = existing.get(path.name)
            if old:
                rename(old["id"], path.name + ".previous-" + suffix)
                renamed.append((old["id"], path.name))
            rename(asset_id, path.name)
            check_asset(api("GET", f"releases/assets/{asset_id}"), path)
            print("Verified published file", path.name)
        updated = api("GET", endpoint)
        present = {a["name"]: a for a in updated["assets"]}
        for path in paths:
            check_asset(present[path.name], path)
    except Exception:
        for _, asset_id in reversed(staged):
            api("DELETE", f"releases/assets/{asset_id}")
        for asset_id, old_name in reversed(renamed):
            rename(asset_id, old_name)
        raise
    return renamed


def publish(folder, env):
    index = folder / MANIFEST
    data = verified_manifest(index.read_bytes())
    tag = "v" + __version__
    repeat = env["GITHUB_REF"] == "refs/heads/main" and env.get("REPUBLISH") == "true"
    if (env["GITHUB_REPOSITORY"] != REPO or data["version"] != __version__
            or (not repeat and env["GITHUB_REF"] != "refs/tags/" + tag)
            or data["commit"] != env["GITHUB_SHA"] or data["build"] != int(env["GITHUB_RUN_NUMBER"])
            or data["attempt"] != int(env["GITHUB_RUN_ATTEMPT"])):
        raise ValueError("Release source mismatch")
    source = "main" if repeat else tag
    if api("GET", "commits/" + source)["sha"] != data["commit"]:
        raise ValueError("Release ref changed")
    paths = []
    for asset in data["assets"].values():
        installer = folder / asset["name"]
        verify_package(installer, asset)
        checksum = folder / (installer.name + ".sha256")
        if checksum.read_text(encoding="ascii").strip() != asset["sha256"] + "  " + installer.name:
            raise ValueError("Checksum mismatch")
        paths.extend([installer, checksum])
    latest = api("GET", "releases/latest")
    if repeat:
        if latest["tag_name"] != tag or latest.get("immutable") or latest["draft"] or latest["prerelease"]:
            raise ValueError("Only the latest mutable stable release can be revised")
        entry = next(a for a in latest["assets"] if a["name"] == MANIFEST)
        with _open(f"{API}/releases/assets/{int(entry['id'])}", {"Accept":"application/octet-stream"}) as f:
            raw = f.read(MAX_MANIFEST + 1)
        old = verified_manifest(raw)
        if (entry.get("digest") != "sha256:" + hashlib.sha256(raw).hexdigest()
                or old["version"] != __version__ or order(data) <= order(old)):
            raise ValueError("Refusing to downgrade the release")
        release = latest
    else:
        previous = latest["tag_name"].removeprefix("v")
        if order(dict(version=previous, build=0, attempt=0))[:3] >= order(data)[:3]:
            raise ValueError("A new tag must advance the version. Use the explicit revision workflow on main.")
        release = next((r for r in api("GET", "releases?per_page=100") if r["tag_name"] == tag), None)
        if release and not release["draft"]:
            raise ValueError("Release already exists")
        if not release:
            release = api("POST", "releases", data=dict(tag_name=tag, draft=True, name="Codex Switcher " + tag,
                                                       target_commitish=data["commit"]))
    build = identifier(data)
    notes = (data["notes"] + f"\n\n[源码 {data['commit'][:7]}]({SITE}/commit/{data['commit']}) · "
             f"[构建 {build}]({SITE}/actions/runs/{int(env['GITHUB_RUN_ID'])})")
    previous = upload(release, [*paths, index], build.replace("+", "-"))
    public = api("PATCH", "releases/" + str(release["id"]),
                 data=dict(name="Codex Switcher " + tag, body=notes, draft=False, prerelease=False, make_latest="true"))
    if public["tag_name"] != tag or public["draft"] or public["prerelease"]:
        raise ValueError("Release not published")
    for asset_id, _ in previous:
        api("DELETE", f"releases/assets/{asset_id}")
    print("Published", public["html_url"], build)


if __name__ == "__main__":
    publish(Path(sys.argv[1]), os.environ)

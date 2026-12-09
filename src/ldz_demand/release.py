"""
Fetch the latest released image from Azure Pipelines, for a host that runs the scheduled job.

The release pipeline (azure-pipelines.yml) runs on a version tag: it checks the code, builds the image and
publishes it as a pipeline artifact, `image/ldz-demand.tar.gz`. A host calls this module before each run,
with the image it already has; it downloads the newest release only if it hasn't got it yet. The host
then loads the file (`docker load`) and runs the job (deploy/docker/run_release.sh does all three).

    python -m ldz_demand.release fetch --out <dir>

The last line printed says what to do next: `LOAD <file name in dir>` for a new release, `CURRENT` if the
newest release is the one already fetched. Exit code 1 on any error, so the host keeps the image it has.

Settings come from the environment (a read-only Azure DevOps token, so the host can't change anything):

    AZDO_ORG_URL      https://dev.azure.com/<organisation>
    AZDO_PROJECT      the project name
    AZDO_PIPELINE_ID  the release pipeline's definition id (in its URL: ...?definitionId=N)
    AZDO_TOKEN        a personal access token with Build: Read only
"""

import argparse
import base64
import json
import os
import shutil
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

API_VERSION = "7.1"
ARTIFACT = "image"
IMAGE_FILE = "ldz-demand.tar.gz"
STATE_FILE = "release.json"
KEEP = 2  # release tarballs kept in --out (the newest and the one before, to roll back)


class ReleaseError(RuntimeError):
    pass


def settings(env=os.environ) -> dict:
    keys = ("AZDO_ORG_URL", "AZDO_PROJECT", "AZDO_PIPELINE_ID", "AZDO_TOKEN")
    missing = [k for k in keys if not env.get(k)]
    if missing:
        raise ReleaseError(f"set {', '.join(missing)}")
    return {k: env[k] for k in keys}


def _request(url: str, token: str):
    auth = base64.b64encode(f":{token}".encode()).decode()
    return urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})


def _get_json(url: str, token: str, opener=urllib.request.urlopen) -> dict:
    with opener(_request(url, token), timeout=60) as response:
        body = response.read()
    try:
        return json.loads(body)
    except ValueError:
        # an expired or wrong token gets a sign-in page, not JSON
        raise ReleaseError(f"not JSON from {url.split('?')[0]} (check AZDO_TOKEN)") from None


def latest_build(cfg: dict, opener=urllib.request.urlopen) -> dict | None:
    """The newest successful run of the release pipeline: {id, tag, commit}, or None if there is none."""
    base = f"{cfg['AZDO_ORG_URL'].rstrip('/')}/{urllib.parse.quote(cfg['AZDO_PROJECT'])}/_apis/build/builds"
    query = urllib.parse.urlencode({
        "definitions": cfg["AZDO_PIPELINE_ID"], "statusFilter": "completed", "resultFilter": "succeeded",
        "queryOrder": "finishTimeDescending", "$top": 1, "api-version": API_VERSION})
    builds = _get_json(f"{base}?{query}", cfg["AZDO_TOKEN"], opener).get("value", [])
    if not builds:
        return None
    build = builds[0]
    ref = build.get("sourceBranch", "")
    return {"id": build["id"], "tag": ref.removeprefix("refs/tags/") if ref.startswith("refs/tags/") else ref,
            "commit": build.get("sourceVersion", "")[:7]}


def artifact_url(cfg: dict, build_id: int, opener=urllib.request.urlopen) -> str:
    base = f"{cfg['AZDO_ORG_URL'].rstrip('/')}/{urllib.parse.quote(cfg['AZDO_PROJECT'])}/_apis/build/builds"
    query = urllib.parse.urlencode({"artifactName": ARTIFACT, "api-version": API_VERSION})
    found = _get_json(f"{base}/{build_id}/artifacts?{query}", cfg["AZDO_TOKEN"], opener)
    url = (found.get("resource") or {}).get("downloadUrl")
    if not url:
        raise ReleaseError(f"build {build_id} has no '{ARTIFACT}' artifact")
    return url


def download_image(url: str, token: str, dest: Path, opener=urllib.request.urlopen) -> None:
    """Download the artifact (a zip) and extract the image tarball to dest, atomically."""
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        archive = Path(tmp) / "artifact.zip"
        with opener(_request(url, token), timeout=600) as response, open(archive, "wb") as out:
            shutil.copyfileobj(response, out, length=1 << 20)
        try:
            with zipfile.ZipFile(archive) as zf:
                member = next((n for n in zf.namelist() if n.endswith("/" + IMAGE_FILE) or n == IMAGE_FILE), None)
                if member is None:
                    raise ReleaseError(f"no {IMAGE_FILE} in the artifact")
                part = Path(tmp) / IMAGE_FILE
                with zf.open(member) as src, open(part, "wb") as out:
                    shutil.copyfileobj(src, out, length=1 << 20)
        except zipfile.BadZipFile:
            raise ReleaseError("the artifact download is not a zip (check AZDO_TOKEN)") from None
        os.replace(part, dest)


def _prune(out: Path, keep: str) -> None:
    tarballs = sorted(out.glob("ldz-demand-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in tarballs[KEEP:]:
        if old.name != keep:
            old.unlink()


def fetch(out: Path, env=os.environ, opener=urllib.request.urlopen) -> str:
    """'LOAD <file>' if a newer release was downloaded to out, else 'CURRENT'."""
    cfg = settings(env)
    out.mkdir(parents=True, exist_ok=True)
    state_path = out / STATE_FILE
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    build = latest_build(cfg, opener)
    if build is None:
        if state:  # older runs expire (retention); the release already here is still the newest
            return "CURRENT"
        raise ReleaseError("the release pipeline has no successful run")
    if state.get("id") == build["id"] and (out / state.get("file", "")).is_file():
        return "CURRENT"
    name = f"ldz-demand-{build['tag'] or build['id']}.tar.gz".replace("/", "-")
    download_image(artifact_url(cfg, build["id"], opener), cfg["AZDO_TOKEN"], out / name, opener)
    state_path.write_text(json.dumps({**build, "file": name}, indent=2) + "\n")
    _prune(out, name)
    print(f"release: {build['tag']} ({build['commit']}, build {build['id']}) -> {name}", file=sys.stderr)
    return f"LOAD {name}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ldz_demand.release")
    sub = parser.add_subparsers(dest="command", required=True)
    p_fetch = sub.add_parser("fetch", help="download the newest release image if it isn't here yet")
    p_fetch.add_argument("--out", type=Path, required=True, help="folder for the tarballs and release.json")
    args = parser.parse_args(argv)
    try:
        print(fetch(args.out))
    except (ReleaseError, OSError, ValueError) as e:  # URLError and HTTPError are OSErrors
        print(f"release: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The release fetcher: asks Azure Pipelines for the newest release and downloads it only when it is new."""

import io
import json
import zipfile

import pytest

from ldz_demand import release

ENV = {"AZDO_ORG_URL": "https://dev.azure.com/org", "AZDO_PROJECT": "my project",
       "AZDO_PIPELINE_ID": "7", "AZDO_TOKEN": "secret"}


def _zip(name="image/ldz-demand.tar.gz", data=b"tarball") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, data)
    return buf.getvalue()


class FakeAzure:
    """Answers the three requests the fetcher makes; records the URLs and auth headers it saw."""

    def __init__(self, builds, artifact=None, archive=None):
        self.builds, self.artifact, self.archive = builds, artifact, archive
        self.urls, self.auth = [], set()

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)
        self.auth.add(request.get_header("Authorization"))
        if "/_apis/build/builds?" in url:
            body = json.dumps({"value": self.builds}).encode()
        elif "/artifacts?" in url:
            body = json.dumps(self.artifact or {}).encode()
        else:
            body = self.archive
        return io.BytesIO(body)


def _azure(build_id=41, tag="v0.2.0", archive=None):
    return FakeAzure(builds=[{"id": build_id, "sourceBranch": f"refs/tags/{tag}", "sourceVersion": "abcdef0123"}],
                     artifact={"resource": {"downloadUrl": f"https://artifacts.example/{build_id}?format=zip"}},
                     archive=archive if archive is not None else _zip())


def test_new_release_is_downloaded_and_remembered(tmp_path):
    azure = _azure()
    assert release.fetch(tmp_path, ENV, azure) == "LOAD ldz-demand-v0.2.0.tar.gz"
    assert (tmp_path / "ldz-demand-v0.2.0.tar.gz").read_bytes() == b"tarball"
    state = json.loads((tmp_path / "release.json").read_text())
    assert state == {"id": 41, "tag": "v0.2.0", "commit": "abcdef0", "file": "ldz-demand-v0.2.0.tar.gz"}
    # the newest successful run of this pipeline, project name quoted, token as basic auth with no user
    assert "definitions=7" in azure.urls[0] and "resultFilter=succeeded" in azure.urls[0]
    assert "/my%20project/" in azure.urls[0]
    assert azure.auth == {"Basic OnNlY3JldA=="}  # base64(":secret")


def test_same_release_is_not_downloaded_again(tmp_path):
    release.fetch(tmp_path, ENV, _azure())
    azure = _azure()
    assert release.fetch(tmp_path, ENV, azure) == "CURRENT"
    assert len(azure.urls) == 1  # only asked which build is newest


def test_newer_release_replaces_and_old_ones_are_pruned(tmp_path):
    for build_id, tag in [(41, "v0.2.0"), (42, "v0.3.0"), (43, "v0.4.0")]:
        assert release.fetch(tmp_path, ENV, _azure(build_id, tag)) == f"LOAD ldz-demand-{tag}.tar.gz"
    kept = sorted(p.name for p in tmp_path.glob("ldz-demand-*.tar.gz"))
    assert len(kept) == release.KEEP and "ldz-demand-v0.4.0.tar.gz" in kept


def test_missing_settings_are_named():
    with pytest.raises(release.ReleaseError, match="AZDO_TOKEN"):
        release.settings({k: v for k, v in ENV.items() if k != "AZDO_TOKEN"})


def test_no_release_yet_is_an_error(tmp_path):
    with pytest.raises(release.ReleaseError, match="no successful run"):
        release.fetch(tmp_path, ENV, FakeAzure(builds=[]))


def test_expired_runs_keep_the_release_already_here(tmp_path):
    release.fetch(tmp_path, ENV, _azure())
    assert release.fetch(tmp_path, ENV, FakeAzure(builds=[])) == "CURRENT"


def test_sign_in_page_instead_of_json_points_at_the_token(tmp_path):
    def sign_in_page(request, timeout=None):
        return io.BytesIO(b"<html>Sign in</html>")

    with pytest.raises(release.ReleaseError, match="AZDO_TOKEN"):
        release.fetch(tmp_path, ENV, sign_in_page)


def test_artifact_without_the_tarball_leaves_nothing_behind(tmp_path):
    with pytest.raises(release.ReleaseError, match="ldz-demand.tar.gz"):
        release.fetch(tmp_path, ENV, _azure(archive=_zip(name="image/other.txt")))
    assert not list(tmp_path.glob("ldz-demand-*")) and not (tmp_path / "release.json").exists()


def test_main_prints_the_next_step_and_fails_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(release, "fetch", lambda out: "CURRENT")
    assert release.main(["fetch", "--out", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "CURRENT"

    def offline(out):
        raise OSError("network unreachable")

    monkeypatch.setattr(release, "fetch", offline)
    assert release.main(["fetch", "--out", str(tmp_path)]) == 1
    assert "network unreachable" in capsys.readouterr().err

"""A catalog written for 1.2 loads unchanged and keeps every hash it had.

The values below were computed at cfdca83 on releases/1.2.0. Named sources, the rights
provider and registry references are additions; a job that uses none of them
must neither be re-embedded (params_sha) nor have its rights rewritten
(access_sha), and its rclone remote must stay byte for byte the same.
"""

from pathlib import Path

from catalog import load_catalog
from catalog.schema import WebdavSource
from config import Settings
from engine.modes import access_sha, job_params_sha
from sources.rclone import build_remote_config

CATALOG_1_2 = """
version: 1
defaults:
  embedding:
    model: nomic-embed-text
jobs:
  - id: hr-policies
    source:
      type: webdav
      label: nextcloud-hr
      url: https://cloud.example.com/remote.php/dav/files/svc-ingest/HR
      vendor: nextcloud
      user: svc-ingest
      pass: ${env:QI_SECRET_NEXTCLOUD_APP_PASSWORD}
    target:
      collection: corporate-knowledge
      connection: primary
      acl_tags: ["dept:hr"]
      acl_groups: ["/hr"]
      acl_rules:
        - prefix: management
          groups: ["/management"]
    mode: upsert
  - id: ops-runbooks
    source:
      type: local
      label: ops-runbooks
      path: /data/local/runbooks
    target:
      collection: ops-runbooks
      connection: primary
    mode: full
    chunking:
      strategy: markdown
"""

ENV = {"QI_SECRET_NEXTCLOUD_APP_PASSWORD": "app-password"}

# Pinned at cfdca83 (releases/1.2.0 before the docling extraction landed).
PARAMS_SHA = {
    "hr-policies": "abd0d09248e25863c2040a7da8e0858b75ff4064929e3e93d1661e25af72c08f",
    "ops-runbooks": "ae1b173abe52c6c85e1dc3ea365f5e51820035fbfcd01d98d6c2c65f74ceb509",
}
ACCESS_SHA_MANAGEMENT = "0b3e217aa3de6310a3c88cf89192101372e86ff1d4f67c26e88d7a86967b4ef6"
REMOTE_CONF = repr(
    (
        "[nextcloud-hr]\ntype = webdav\n"
        "url = https://cloud.example.com/remote.php/dav/files/svc-ingest/HR\n"
        "vendor = nextcloud\nuser = svc-ingest\npass = obscured(app-password)\n",
        "nextcloud-hr:",
    )
)


def _load(tmp_path: Path) -> dict[str, object]:
    path = tmp_path / "jobs.yaml"
    path.write_text(CATALOG_1_2, encoding="utf-8")
    result = load_catalog(path, Settings(), environ=ENV, known_connections={"primary"})
    assert result.ok, result.errors
    return {job.id: job for job in result.jobs}


def test_a_1_2_catalog_keeps_its_params_sha(tmp_path: Path) -> None:
    jobs = _load(tmp_path)
    for job_id, expected in PARAMS_SHA.items():
        assert job_params_sha(jobs[job_id], Settings()) == expected  # type: ignore[arg-type]


def test_a_1_2_catalog_keeps_its_rights_sha(tmp_path: Path) -> None:
    job = _load(tmp_path)["hr-policies"]
    access = job.target.access_payload("management/plan.pdf")  # type: ignore[attr-defined]
    assert access_sha(access) == ACCESS_SHA_MANAGEMENT


def test_a_1_2_catalog_keeps_its_rclone_remote(tmp_path: Path) -> None:
    job = _load(tmp_path)["hr-policies"]
    source = job.source  # type: ignore[attr-defined]
    assert isinstance(source, WebdavSource)
    conf, remote = build_remote_config(source, ENV, lambda value: f"obscured({value})")[:2]
    assert repr((conf, remote)) == REMOTE_CONF

"""An upgrade must not re-embed: the parameter hash of a plain job is pinned."""

from catalog.schema import JobConfig
from config import Settings
from engine.modes import job_params_sha

# job_params_sha of the job below as computed by release 1.2 (cfdca83).
PINNED = "abd0d09248e25863c2040a7da8e0858b75ff4064929e3e93d1661e25af72c08f"


def test_a_job_without_new_options_keeps_its_parameter_hash() -> None:
    job = JobConfig.model_validate(
        {
            "id": "pinned",
            "mode": "upsert",
            "source": {"type": "local", "label": "docs", "path": "/data/local/docs"},
            "target": {"collection": "col-a", "connection": "db-a"},
            "embedding": {"model": "nomic-embed-text"},
        }
    )
    assert job_params_sha(job, Settings(_env_file=None)) == PINNED

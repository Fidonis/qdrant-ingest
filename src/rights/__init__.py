"""Document rights derived from the source system at every run."""

from rights.model import DerivedRights, Grant
from rights.nextcloud import RightsError, derive_job_rights

__all__ = ["DerivedRights", "Grant", "RightsError", "derive_job_rights"]

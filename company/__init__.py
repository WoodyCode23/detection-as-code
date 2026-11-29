"""A fictional company profile for the virtual security team (see docs/soc-agents.md).

Everything in company/profile.yaml is invented. The loader validates it against company/schema.json plus the
cross-references a schema cannot express, and can hand the assets to the intel stack model.
"""

from .loader import (CompanyError, Profile, load_profile, profile_problems, validate_profile)

__all__ = ["CompanyError", "Profile", "load_profile", "profile_problems", "validate_profile"]

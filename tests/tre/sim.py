"""Where tre-simulation is. BIOCHEF_TRE_SIM is the path of its checkout."""

import os

SIM = os.getenv("BIOCHEF_TRE_SIM", "")
ISSUER = os.getenv("BIOCHEF_TRE_LS_LOGIN", "https://mockaai.adele.test/oidc/")

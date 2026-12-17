"""A17. Local synthetic execution only. No model service transport."""
VERSION = "a17.offline.1"
CASES = tuple("003 004 029 034 036 038 045 046 047 048 049 050 056 057 058 059 069".split())
EARLY = frozenset(("003", "004"))
OVERLAY = frozenset(("034", "036"))
EIGHT = frozenset(("050", "056", "057", "058"))
NEW = frozenset(("045", "046", "047", "048", "049"))
LAWYERS = ("GPT", "Seed")
LABEL = "OFFLINE_SYNTHETIC_ONLY"

"""``uv run python -m selfmcp_core.connectors > docs/schemas/connector.v1.json``"""

import json

from selfmcp_core.connectors.manifest import json_schema

print(json.dumps(json_schema(), indent=2, sort_keys=True, ensure_ascii=False))

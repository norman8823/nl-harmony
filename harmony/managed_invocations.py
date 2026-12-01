"""Shared, narrowly scoped Codex write invocation and recorder admission contract."""
import json
from pathlib import Path


def codex_writer(model: str, effort: str, root: Path) -> list[str]:
    root = root.resolve()
    filesystem = {':root': 'read', ':tmpdir': 'write', ':slash_tmp': 'write', str(root): 'write'}
    # Managed edits never authorize commits, changing Harmony state or changing provider instructions.
    for name in ('.git', '.workflow', '.codex', '.agents'):
        filesystem[str(root / name)] = 'read'
    table = '{' + ','.join(json.dumps(k) + '=' + json.dumps(v) for k, v in filesystem.items()) + '}'
    return ['codex', 'exec', '--json', '-c', 'permissions.managed_write.filesystem=' + table,
            '-c', 'permissions.managed_write.network={enabled=true,allow_local_binding=true,'
                  'domains={"127.0.0.1"="allow","localhost"="allow"}}',
            '-c', 'features.network_proxy=true', '-c', 'default_permissions="managed_write"',
            '-m', model, '-c', 'model_reasoning_effort=' + effort, '-']

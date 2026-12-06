"""The read-only image catalog from the installed channel declaration."""

import hashlib
import json
from pathlib import Path

import yaml

from .execution import MODELS

OPERATIONS = {'image.generate', 'image.edit'}
STATES = {'enabled', 'disabled', 'catalog_only', 'adapter_connected_unverified'}


def load_catalog(path):
    if not path:
        return None
    try:
        with Path(path).open('rb') as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return None
        declaration = yaml.safe_load(raw)
        if (not isinstance(declaration, dict) or type(declaration.get('schema_version')) is not int
                or declaration['schema_version'] != 1 or declaration.get('channel_id') != 'chatgpt'
                or not isinstance(declaration.get('capabilities'), list)):
            return None

        entries = []
        seen = set()
        for item in declaration['capabilities']:
            if not isinstance(item, dict):
                return None
            operation, model = item.get('operation'), item.get('model_id')
            if item.get('type') != 'image' or operation not in OPERATIONS or model not in MODELS:
                continue
            capability = item.get('capability_id')
            state = item.get('execution_state')
            schema = item.get('parameter_schema')
            if (not isinstance(capability, str) or not capability or capability in seen
                    or state not in STATES or not isinstance(schema, dict)):
                return None
            seen.add(capability)
            entry = {'capability_id': capability, 'type': 'image', 'model_id': model,
                     'operation': operation, 'parameter_schema': schema, 'execution_state': state}
            if isinstance(item.get('display_name'), str):
                entry['display_name'] = item['display_name']
            entries.append(entry)
        json.dumps(entries, allow_nan=False)
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        return None

    return {'schema_version': 1, 'channel_id': 'chatgpt',
            'version': hashlib.sha256(raw).hexdigest(), 'capabilities': entries}


def project_catalog(catalog, models, accepting):
    capabilities = [
        {**item, 'execution_state': 'disabled'}
        if item['execution_state'] == 'enabled' and (not accepting or item['model_id'] not in models)
        else item
        for item in catalog['capabilities']
    ]
    return {**catalog, 'capabilities': capabilities}

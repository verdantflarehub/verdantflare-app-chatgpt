"""Membership coverage alone does not determine the billable unit or quantity."""
from .capabilities import OPERATIONS, project_catalog
from .execution import QUALITIES


def inquiry(value, catalog, models, accepting):
    def error(code, field=None, status=422):
        detail = {'code': code}
        if field:
            detail['field'] = field
        return {'error': detail}, status

    action = value.get('action')
    if action not in ('list', 'quote'):
        return error('invalid_argument', 'action')
    required = ['action', 'operation']
    if action == 'quote':
        required.extend(['model_id', 'count', 'spec'])
    for key in required:
        if key not in value:
            return error('invalid_argument', key)
    if set(value) - set(required):
        return error('unsupported_parameter', 'request')
    operation = value['operation']
    if not isinstance(operation, str) or operation not in OPERATIONS:
        return error('capability_not_supported', status=400)
    entries = project_catalog(catalog, models, accepting)['capabilities'] if catalog else []
    enabled = sorted({item['model_id'] for item in entries
                      if item['execution_state'] == 'enabled' and item['operation'] == operation})
    references = [0] if operation == 'image.generate' else list(range(1, 13))
    if action == 'list':
        return dict(source='chatgpt', models=[
            dict(model_id=model, operation=operation, unit=None, quality=sorted(QUALITIES),
                 reference_count=references) for model in enabled]), 200
    if not isinstance(value['model_id'], str) or not value['model_id']:
        return error('invalid_argument', 'model_id')
    if value['model_id'] not in enabled:
        return error('capability_not_supported', status=400)
    if type(value['count']) is not int or not 1 <= value['count'] <= 12:
        return error('invalid_argument', 'count')
    spec = value['spec']
    if not isinstance(spec, dict):
        return error('invalid_argument', 'spec')
    if set(spec) - {'quality', 'reference_count'}:
        return error('unsupported_parameter', 'spec')
    quality = spec.get('quality', 'high')
    if not isinstance(quality, str) or quality not in QUALITIES:
        return error('invalid_argument', 'spec.quality')
    count = spec.get('reference_count', references[0])
    if type(count) is not int or count not in references:
        return error('invalid_argument', 'spec.reference_count')
    return dict(source='chatgpt', model_id=value['model_id'], operation=operation,
                count=value['count'], status='unknown', amount=None, unit=None,
                reason='membership_rate_unknown'), 200

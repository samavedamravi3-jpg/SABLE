"""Bounded access to NERDD's job-based prediction API.

NERDD (https://nerdd.univie.ac.at) hosts QSAR modules behind one REST API. A job is
submitted for a batch of molecules, polled until complete, and its results are then
read page by page. Each runtime invocation makes bounded, non-retrying requests: the
runtime owns scheduling, so waiting never happens inside a handler.

Module result fields follow each module's ``nerdd.yml`` configuration
(https://github.com/molinfo-vienna). Raw outputs are reduced to plain per-molecule
numbers; absent or abstained predictions are omitted, never replaced by zero.
"""
import json
import math
import re
from statistics import mean
import time

import httpx
from sable_runtime.diagnostics import DiagnosticError, failed_job, http_error


MAX_RESPONSE_BYTES = 4_000_000
REQUEST_DEADLINE_SECONDS = 30
POLL_DEADLINE_SECONDS = 120
MAX_ROWS = 10_000
REJECTED_STATUSES = {400, 401, 403, 404, 405, 413, 415, 422, 429}

SUBSTRATE_ISOZYMES = {
    'prediction_1a2': 'cyp1a2_substrate', 'prediction_2a6': 'cyp2a6_substrate',
    'prediction_2b6': 'cyp2b6_substrate', 'prediction_2c8': 'cyp2c8_substrate',
    'prediction_2c9': 'cyp2c9_substrate', 'prediction_2c19': 'cyp2c19_substrate',
    'prediction_2d6': 'cyp2d6_substrate', 'prediction_2e1': 'cyp2e1_substrate',
    'prediction_3a4': 'cyp3a4_substrate',
}
INHIBITION = {
    'prediction_1': 'cyp1a2_inhibition', 'prediction_2': 'cyp2c9_inhibition',
    'prediction_3': 'cyp2c19_inhibition', 'prediction_4': 'cyp2d6_inhibition',
    'prediction_5': 'cyp3a4_inhibition',
}
PROMISCUITY = {
    'prediction_1': 'promiscuity_target_based', 'prediction_2': 'promiscuity_target_based_high',
    'prediction_3': 'promiscuity_cell_based', 'prediction_4': 'promiscuity_cell_based_high',
    'prediction_5': 'promiscuity_cell_based_extended',
    'prediction_6': 'promiscuity_cell_based_extended_high',
}

# ``api_id`` is NERDD's own module id when it differs from the SABLE id. ``params``
# are required by NERDD: jobs that leave its boolean parameters unset are rejected.
MODULES = {
    'cypstrate': {
        'api_id': 'cypstrate', 'level': 'molecule', 'batch_size': 50,
        'params': {'prediction_mode': 'best_performance'},
        'properties': (*SUBSTRATE_ISOZYMES.values(), 'cyp_substrate_count', 'cyp_substrate_coverage'),
    },
    'cyplebrity': {
        'api_id': 'cyplebrity', 'level': 'molecule', 'batch_size': 50, 'params': {},
        'properties': (*INHIBITION.values(), 'cyp_inhibition_risk'),
    },
    'hitdexter3': {
        'api_id': 'hitdexter3', 'level': 'molecule', 'batch_size': 50, 'params': {},
        'properties': (*PROMISCUITY.values(), 'promiscuity_risk'),
    },
    'np_scout': {
        'api_id': 'np-scout', 'level': 'molecule', 'batch_size': 50,
        'params': {'contour_lines': False, 'quality': 'low'},
        'properties': ('np_likeness',),
    },
    'skin_doctor_cp': {
        'api_id': 'skin-doctor-cp', 'level': 'molecule', 'batch_size': 25, 'params': {},
        'properties': ('skin_sensitization_p_value', 'skin_nonsensitization_p_value'),
    },
    'fame3r': {
        'api_id': 'fame3r', 'level': 'atom', 'batch_size': 10,
        'params': {'metabolism_subset': 'all', 'fame_score': False, 'shannon_entropy': False},
        'properties': ('som_max_probability', 'som_mean_probability', 'som_count'),
    },
    'awesom': {
        'api_id': 'awesom', 'level': 'atom', 'batch_size': 10, 'params': {},
        'properties': ('awesom_som_max_probability', 'awesom_som_mean_probability',
                       'awesom_som_count', 'awesom_total_uncertainty'),
    },
}


def _number(value):
    """Read a finite nonnegative number. Booleans are reserved for flags."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _unit_score(value):
    """Probabilities and conformal p-values share bounds but have distinct meanings."""
    number = _number(value)
    return number if number is not None and number <= 1 else None


def _flag(value):
    """Parse a provider boolean. Anything ambiguous is missing, not truthy."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in {'true', 'false', '1', '0'}:
        return value.strip().lower() in {'true', '1'}
    return None


def _mapped(row, fields):
    values = {}
    for source, name in fields.items():
        number = _unit_score(row.get(source))
        if number is not None:
            values[name] = number
    return values


def _substrate_label(value):
    """Encode a CYPstrate label. An abstention ("No prediction") is missing, not 0.0."""
    label = str(value or '').strip().lower().replace('_', '-').replace(' ', '-')
    if label == 'non-substrate':
        return 0.0
    if label == 'substrate':
        return 1.0
    return None


def _cypstrate(rows):
    row = rows[0]
    values = {}
    for source, name in SUBSTRATE_ISOZYMES.items():
        encoded = _substrate_label(row.get(source))
        if encoded is not None:
            values[name] = encoded
    resolved = [values[name] for name in SUBSTRATE_ISOZYMES.values() if name in values]
    if not resolved:
        return {}  # Nothing resolved: an explicit exclusion, not a measurement.
    values['cyp_substrate_coverage'] = float(len(resolved))
    # The consensus model abstains when its classifiers disagree. Summing only the
    # resolved isozymes would make an uncertain molecule look clean, so the count is
    # reported only when every isozyme resolved; coverage always says how many did.
    if len(resolved) == len(SUBSTRATE_ISOZYMES):
        values['cyp_substrate_count'] = float(sum(resolved))
    return values


def _with_maximum(fields, name):
    def extract(rows):
        values = _mapped(rows[0], fields)
        # A maximum over only some endpoints would understate the risk, so the
        # aggregate is reported only when every component resolved.
        if values and len(values) == len(fields):
            values[name] = max(values.values())
        return values
    return extract


def _site_of_metabolism(prefix, *, uncertainty=False):
    """Summarize identified atoms. A missing flag leaves the total unknown."""
    def extract(rows):
        values = {}
        probabilities = [p for row in rows if (p := _unit_score(row.get('prediction'))) is not None]
        if probabilities:
            values[prefix + 'som_max_probability'] = max(probabilities)
            values[prefix + 'som_mean_probability'] = sum(probabilities) / len(probabilities)
        flags = [_flag(row.get('prediction_binary')) for row in rows]
        if None not in flags:
            values[prefix + 'som_count'] = sum(flags)
        if uncertainty:
            numbers = [n for row in rows if (n := _number(row.get('total_uncertainty'))) is not None]
            if numbers:
                values['awesom_total_uncertainty'] = mean(numbers)
        return values
    return extract


EXTRACTORS = {
    'cypstrate': _cypstrate,
    'cyplebrity': _with_maximum(INHIBITION, 'cyp_inhibition_risk'),
    'hitdexter3': _with_maximum(PROMISCUITY, 'promiscuity_risk'),
    'np_scout': lambda rows: _mapped(rows[0], {'probability': 'np_likeness'}),
    'skin_doctor_cp': lambda rows: _mapped(rows[0], {
        'p_sens_class': 'skin_sensitization_p_value',
        'p_nonsens_class': 'skin_nonsensitization_p_value'}),
    'fame3r': _site_of_metabolism(''),
    'awesom': _site_of_metabolism('awesom_', uncertainty=True),
}


def _job_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value):
        raise ValueError('NERDD returned an invalid job identifier')
    return value


def _spec(module):
    if module not in MODULES:
        raise ValueError('Unsupported NERDD module')
    return MODULES[module]


def _form(value):
    return 'True' if value is True else 'False' if value is False else str(value)


def _request(context, method, path, *, accept=(200,), **kwargs):
    """Make one bounded request. Returns (status, JSON object or None)."""
    endpoint = context.service.endpoint.rstrip('/')
    deadline = time.monotonic() + REQUEST_DEADLINE_SECONDS
    submitting = method == 'POST'
    try:
        # No retries, redirects, or environment proxies: one request per invocation.
        with httpx.Client(timeout=httpx.Timeout(20, connect=5), follow_redirects=False,
                          transport=httpx.HTTPTransport(retries=0), trust_env=False) as client:
            with client.stream(method, endpoint + path, headers={'Accept': 'application/json'},
                               **kwargs) as response:
                if response.status_code not in accept:
                    raise http_error('NERDD request failed', response, response.iter_bytes,
                                     deadline=deadline,
                                     submission_rejected=submitting and response.status_code in REJECTED_STATUSES)
                if response.status_code in (202, 404):
                    return response.status_code, None  # Accepted result-page signals have no usable body.
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_RESPONSE_BYTES or time.monotonic() > deadline:
                        raise ValueError('NERDD response exceeded size or time bounds')
                status = response.status_code
    except DiagnosticError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise DiagnosticError('NERDD request failed or returned an invalid response') from exc
    if not content:
        return status, None
    try:
        body = json.loads(content)
    except ValueError as exc:
        raise DiagnosticError('NERDD returned a non-JSON response; check the service endpoint',
                              http_status=status) from exc
    if not isinstance(body, dict):
        raise DiagnosticError('NERDD returned a non-object response', http_status=status)
    return status, body


def submit(payload, context):
    spec = _spec(payload['module'])
    form = {'inputs': [row['smiles'] for row in payload['molecules']],
            **{key: _form(value) for key, value in spec['params'].items()}}
    _, job = _request(context, 'POST', '/' + spec['api_id'] + '/jobs', data=form)
    return {'remote_id': _job_id((job or {}).get('id'))}


def _unparsed(row):
    # A parse failure can have an aligned mol_id and a synthetic echo. It cannot
    # supply a measurement, even if the provider also sent numeric fields.
    return ('input_smiles' in row and row['input_smiles'] is None) or (
        'input_smiles' not in row and row.get('input_text') == f"user_input_{row.get('mol_id')}")


def _rows_by_molecule(rows, molecules):
    """Check submission indices against raw echoes. Parsed SMILES may be canonicalized."""
    by_text = {}
    for index, molecule in enumerate(molecules):
        by_text.setdefault(molecule['smiles'], []).append(index)
    grouped = {}
    for row in rows:
        index, echo = row.get('mol_id'), row.get('input_text')
        if echo is not None and not isinstance(echo, str):
            raise ValueError('NERDD result identity is invalid')
        echo = (echo or '').strip()
        if type(index) is int and 0 <= index < len(molecules):
            placeholder = _unparsed(row) and echo == f'user_input_{index}'
            if echo and not placeholder and echo != molecules[index]['smiles']:
                raise ValueError('NERDD result identity does not match the submitted molecule')
        else:
            matches = by_text.get(echo, [])
            if len(matches) != 1:
                raise ValueError('NERDD result identity is missing or ambiguous')
            index = matches[0]
        grouped.setdefault(index, []).append(row)
    return grouped


def _exclusion(molecule, rows, reason='No NERDD prediction returned'):
    """Keep the first usable provider problem, bounded to the public exclusion schema."""
    for row in rows:
        problems = row.get('problems')
        if not isinstance(problems, list):
            continue
        for problem in problems:
            if not isinstance(problem, list) or len(problem) != 2:
                continue
            code, message = problem
            if isinstance(code, str) and isinstance(message, str) and code.strip() and message.strip():
                return {'id': molecule['id'], 'code': ' '.join(code.split())[:64],
                        'reason': ' '.join(message.split())[:256]}
    return {'id': molecule['id'], 'reason': reason}


def _check_job(job, remote_id, module):
    if (not isinstance(job, dict) or job.get('id', remote_id) != remote_id
            or job.get('job_type', module) not in (module, _spec(module)['api_id'])):
        raise ValueError('NERDD job identity does not match the requested job and module')


def _read_results(remote_id, job, payload, context):
    # With an unknown entry count NERDD can advertise a next page forever.
    # A known page count takes precedence over missing or stale links.
    module = payload['module']
    limit = len(payload['molecules']) + 5
    total = job.get('num_pages_total')
    path = '/' + _spec(module)['api_id'] + '/jobs/' + remote_id + '/results'
    deadline = time.monotonic() + POLL_DEADLINE_SECONDS
    rows = []
    for page in range(1, limit + 1):
        if time.monotonic() > deadline:
            raise DiagnosticError('NERDD result pagination exceeded its time bound')
        status, body = _request(context, 'GET', path, accept=(200, 202, 404), params={'page': page})
        if status == 202:
            return None  # Poll again without publishing any of the earlier pages.
        if status == 404:
            if page == 1 or total is not None:
                raise DiagnosticError('NERDD result page is missing', http_status=404)
            return rows
        if not body:
            raise ValueError('NERDD result page is empty')
        page_job = body.get('job', {})
        _check_job(page_job, remote_id, module)
        page_total = page_job.get('num_pages_total')
        if page_total is not None:
            if total is not None and total != page_total:
                raise ValueError('NERDD result page counts disagree')
            total = page_total
        if total is not None and (type(total) is not int or not page <= total <= limit):
            raise ValueError('NERDD result pagination exceeded its bounds')
        pagination = body.get('pagination', {})
        if not isinstance(pagination, dict):
            raise ValueError('NERDD result pagination is invalid')
        number = pagination.get('page', page)
        if type(number) is not int or number != page:
            raise ValueError('NERDD returned the wrong result page')
        incomplete = pagination.get('is_incomplete', False)
        if type(incomplete) is not bool:
            raise ValueError('NERDD page completion flag is invalid')
        if incomplete:
            return None
        data = body.get('data')
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise ValueError('NERDD result page is invalid')
        if any(row.get('job_id', remote_id) != remote_id for row in data):
            raise ValueError('NERDD result job identity does not match the requested job')
        rows.extend(data)
        if len(rows) > MAX_ROWS:
            raise ValueError('NERDD returned excess result rows')
        if total is not None:
            if page == total:
                return rows
        elif 'next_url' not in pagination:
            raise ValueError('NERDD did not indicate whether the result page is final')
        elif pagination['next_url'] is None:
            return rows
        elif not isinstance(pagination['next_url'], str) or not pagination['next_url'].strip():
            raise ValueError('NERDD next page indicator is invalid')
    raise ValueError('NERDD result pagination exceeded its bounds')


def poll(remote_id, payload, context):
    remote_id = _job_id(remote_id)
    spec = _spec(payload['module'])
    _, job = _request(context, 'GET', '/' + spec['api_id'] + '/jobs/' + remote_id)
    job = job or {}
    _check_job(job, remote_id, payload['module'])
    status = str(job.get('status', '')).strip().lower()
    if status == 'failed':
        return failed_job('NERDD job failed for module ' + payload['module'], context,
                          details={'remote_id': remote_id})
    if status != 'completed':
        return {'status': 'running'}
    rows = _read_results(remote_id, job, payload, context)
    if rows is None:
        return {'status': 'running'}
    molecules = payload['molecules']
    extract = EXTRACTORS[payload['module']]
    grouped = _rows_by_molecule(rows, molecules)
    measurements, exclusions = [], []
    for index, molecule in enumerate(molecules):
        group = grouped.get(index, [])
        if spec['level'] == 'molecule' and len(group) > 1:
            raise ValueError('NERDD returned several rows for one molecule')
        if not group or any(_unparsed(row) for row in group):
            exclusions.append(_exclusion(molecule, group))
            continue
        if spec['level'] == 'atom':
            atom_ids = [row.get('atom_id') for row in group]
            if (any(type(atom) is not int or atom < 0 for atom in atom_ids)
                    or len(set(atom_ids)) != len(atom_ids)):
                exclusions.append(_exclusion(molecule, group, 'Invalid or duplicate NERDD atom identity'))
                continue
        properties = extract(group)
        if properties:
            measurements.append({**molecule, 'properties': properties})
        else:
            exclusions.append(_exclusion(molecule, group))
    if not measurements:
        return failed_job('NERDD returned no usable predictions', context,
                          details={'exclusions': exclusions, 'remote_id': remote_id})
    return {'status': 'partial' if exclusions else 'succeeded', 'result': {
        'kind': 'molecular_properties', 'provider': 'nerdd', 'module': payload['module'],
        'level': spec['level'], 'measurements': measurements, 'exclusions': exclusions}}

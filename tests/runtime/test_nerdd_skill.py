"""NERDD skill contract, scientific invariants and durable runtime integration (no live HTTP)."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs

import httpx
from jsonschema import Draft202012Validator
import pytest

from sable_runtime.contracts import Action, Budget
from sable_runtime.diagnostics import DiagnosticError, capture_error
from sable_runtime.executor import Executor, ServiceBinding
from sable_runtime.jobs import JobManager
from sable_runtime.ledger import Ledger
from sable_runtime.registry import SkillRegistry
from sable_runtime.skill_validation import validate_package


PACKAGE = Path(__file__).resolve().parents[2] / 'skills' / 'nerdd'
MANIFEST = json.loads((PACKAGE / 'manifest.json').read_text())
SCHEMA = MANIFEST['remote_jobs']['predictions']['output_schema']
ENDPOINT = 'https://nerdd.invalid/api'


def module(name='remote'):
    spec = importlib.util.spec_from_file_location('nerdd_' + name, PACKAGE / (name + '.py'))
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


remote, operations = module(), module('operations')


def context(**kwargs):
    return SimpleNamespace(service=SimpleNamespace(endpoint=ENDPOINT), secret=None,
                           results={}, campaign_id='owned', action_id='predict', **kwargs)


def molecules(count=2):
    return [{'id': f'm{index}', 'smiles': 'C' * (index + 1)} for index in range(count)]


@pytest.fixture
def served(monkeypatch):
    """Route every provider request through a function and record it."""
    requests = []
    state = {'respond': lambda request: httpx.Response(500)}
    def handle(transport, request):
        requests.append(request)
        return state['respond'](request)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', handle)
    return SimpleNamespace(requests=requests, respond=lambda function: state.update(respond=function))


def page(rows, more=False):
    return {'data': rows, 'pagination': {'next_url': 'next' if more else None}}


def results_server(job, pages):
    """A NERDD that reports ``job`` and serves ``pages`` (page number -> body)."""
    def respond(request):
        if request.url.path.endswith('/results'):
            number = int(request.url.params['page'])
            if number not in pages:
                return httpx.Response(404, json={'detail': 'not found'})
            return httpx.Response(200, json=pages[number])
        return httpx.Response(200, json=job)
    return respond


def poll(module_id, count=2):
    """Run one poll over the served NERDD and validate any result against the manifest."""
    payload = {'module': module_id, 'molecules': molecules(count)}
    output = remote.poll('job-1', payload, context())
    if output['status'] in {'succeeded', 'partial'}:
        Draft202012Validator(SCHEMA).validate(output['result'])
        json.dumps(output, allow_nan=False)
    return output


def properties_of(output, index=0):
    return output['result']['measurements'][index]['properties']


# --------------------------------------------------------------------------- package

def test_package_validates_and_installs():
    skill = validate_package(PACKAGE)
    assert skill.manifest.id == 'nerdd'
    assert skill.manifest.requirements.services == ['nerdd']
    assert 'remote.py' in skill.files and 'operations.py' in skill.files


def test_every_object_schema_is_closed():
    def walk(value):
        if isinstance(value, dict):
            if value.get('type') == 'object':
                assert value.get('additionalProperties') is False
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(MANIFEST)


def test_manifest_tracks_the_module_table():
    declared = MANIFEST['operations'][0]['input_schema']['properties']['module']['enum']
    assert declared == list(remote.MODULES)
    names = SCHEMA['properties']['measurements']['items']['properties']['properties']['properties']
    assert set(names) == {name for spec in remote.MODULES.values() for name in spec['properties']}
    assert operations.BATCH_SIZES == {key: spec['batch_size'] for key, spec in remote.MODULES.items()}
    assert max(operations.BATCH_SIZES.values()) <= SCHEMA['properties']['measurements']['maxItems']


def test_input_schema_rejects_bad_requests():
    validator = Draft202012Validator(MANIFEST['operations'][0]['input_schema'])
    assert not list(validator.iter_errors({'module': 'cyplebrity', 'molecules': molecules(1)}))
    for bad in [{'module': 'unknown', 'molecules': molecules(1)},
                {'module': 'cyplebrity', 'molecules': []},
                {'module': 'cyplebrity', 'molecules': molecules(101)},
                {'module': 'cyplebrity', 'molecules': [{'id': 'a'}]},
                {'module': 'cyplebrity', 'molecules': molecules(1), 'extra': 1}]:
        assert list(validator.iter_errors(bad))


# ------------------------------------------------------------------------ operations

def queue(module_id, count):
    ctx = context(submit_jobs=Mock(return_value={'kind': 'remote_batch', 'jobs': []}))
    operations.predict({'module': module_id, 'molecules': molecules(count)}, ctx)
    return ctx.submit_jobs.call_args.args


def test_queueing_splits_into_module_sized_jobs_in_order():
    name, payloads = queue('fame3r', 25)
    assert name == 'predictions'
    assert [len(p['molecules']) for p in payloads] == [10, 10, 5]
    assert [m['id'] for p in payloads for m in p['molecules']] == [f'm{i}' for i in range(25)]
    assert {p['module'] for p in payloads} == {'fame3r'}
    assert [len(p['molecules']) for p in queue('cyplebrity', 100)[1]] == [50, 50]
    assert [len(p['molecules']) for p in queue('skin_doctor_cp', 30)[1]] == [25, 5]


def test_duplicate_identities_are_rejected_before_queueing():
    ctx = context(submit_jobs=Mock())
    duplicated = [{'id': 'a', 'smiles': 'C'}, {'id': 'a', 'smiles': 'CC'}]
    with pytest.raises(ValueError, match='unique'):
        operations.predict({'module': 'cyplebrity', 'molecules': duplicated}, ctx)
    ctx.submit_jobs.assert_not_called()


# -------------------------------------------------------------------------- submit

def test_submit_posts_one_form_with_required_module_parameters(served):
    served.respond(lambda request: httpx.Response(200, json={'id': 'job-9', 'status': 'created'}))
    payload = {'module': 'np_scout', 'molecules': molecules(2)}
    assert remote.submit(payload, context()) == {'remote_id': 'job-9'}
    request, = served.requests
    assert request.method == 'POST' and str(request.url) == ENDPOINT + '/np-scout/jobs'
    assert parse_qs(request.content.decode()) == {
        'inputs': ['C', 'CC'], 'contour_lines': ['False'], 'quality': ['low']}
    assert 'Authorization' not in request.headers


@pytest.mark.parametrize('module_id,path,form', [
    ('cypstrate', '/cypstrate/jobs', {'prediction_mode': ['best_performance']}),
    ('cyplebrity', '/cyplebrity/jobs', {}),
    ('skin_doctor_cp', '/skin-doctor-cp/jobs', {}),
    ('fame3r', '/fame3r/jobs', {'metabolism_subset': ['all'], 'fame_score': ['False'],
                                'shannon_entropy': ['False']}),
])
def test_submit_uses_nerdd_ids_and_defaults(module_id, path, form, served):
    served.respond(lambda request: httpx.Response(200, json={'id': 'job-9'}))
    remote.submit({'module': module_id, 'molecules': molecules(1)}, context())
    assert served.requests[0].url.path == '/api' + path
    assert parse_qs(served.requests[0].content.decode()) == {'inputs': ['C'], **form}


def test_submit_rejection_is_marked_and_never_retried(served):
    served.respond(lambda request: httpx.Response(429, json={'detail': 'busy'}))
    with pytest.raises(DiagnosticError) as error:
        remote.submit({'module': 'cyplebrity', 'molecules': molecules(1)}, context())
    assert len(served.requests) == 1
    assert error.value.submission_rejected is True and error.value.http_status == 429
    assert capture_error(error.value, phase='submit')['provider_error'] == {'detail': 'busy'}


def test_server_errors_are_not_treated_as_rejected_submissions(served):
    served.respond(lambda request: httpx.Response(503, text='unavailable'))
    with pytest.raises(DiagnosticError) as error:
        remote.submit({'module': 'cyplebrity', 'molecules': molecules(1)}, context())
    assert error.value.submission_rejected is False and len(served.requests) == 1


def test_redirects_are_not_followed(served):
    served.respond(lambda request: httpx.Response(302, headers={'location': 'https://evil.invalid'}))
    with pytest.raises(DiagnosticError):
        remote.submit({'module': 'cyplebrity', 'molecules': molecules(1)}, context())
    assert len(served.requests) == 1


@pytest.mark.parametrize('response', [httpx.Response(200, text='<html>wrong endpoint</html>'),
                                      httpx.Response(200, json={'status': 'created'}),
                                      httpx.Response(200, json={'id': '../escape'}),
                                      httpx.Response(200, json=[1, 2])])
def test_bad_submit_responses_fail_explicitly(response, served):
    served.respond(lambda request: response)
    with pytest.raises((DiagnosticError, ValueError)):
        remote.submit({'module': 'cyplebrity', 'molecules': molecules(1)}, context())


def test_unknown_module_is_refused_without_a_request(served):
    with pytest.raises(ValueError):
        remote.submit({'module': 'unknown', 'molecules': molecules(1)}, context())
    assert served.requests == []


# ---------------------------------------------------------------------------- poll

@pytest.mark.parametrize('status', ['created', 'running', 'pending', ''])
def test_unfinished_jobs_keep_running_without_reading_results(status, served):
    served.respond(lambda request: httpx.Response(200, json={'status': status}))
    assert poll('cyplebrity') == {'status': 'running'}
    assert len(served.requests) == 1


def test_failed_job_is_terminal_with_explanation(served):
    served.respond(lambda request: httpx.Response(200, json={'status': 'failed'}))
    output = poll('cyplebrity')
    assert output['status'] == 'failed' and 'result' not in output
    assert 'cyplebrity' in output['diagnostics']['message']


def test_unready_result_page_leaves_the_job_running(served):
    def respond(request):
        if request.url.path.endswith('/results'):
            return httpx.Response(202, json={'detail': 'not ready'})
        return httpx.Response(200, json={'status': 'completed'})
    served.respond(respond)
    assert poll('cyplebrity') == {'status': 'running'}


def test_cyplebrity_end_to_end_with_pagination_and_mol_id_identity(served):
    first = {'mol_id': 1, **{f'prediction_{n}': 0.1 * n for n in range(1, 6)}}
    second = {'mol_id': 0, 'prediction_1': 0.9, 'prediction_5': 0.3}
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2},
                                  {1: page([first], more=True), 2: page([second])}))
    output = poll('cyplebrity')
    assert output['status'] == 'succeeded'
    by_id = {m['id']: m['properties'] for m in output['result']['measurements']}
    # The risk maximum needs every endpoint; m0 has only two, so none is reported.
    assert by_id['m0'] == {'cyp1a2_inhibition': 0.9, 'cyp3a4_inhibition': 0.3}
    assert by_id['m1']['cyp3a4_inhibition'] == 0.5 and by_id['m1']['cyp_inhibition_risk'] == 0.5
    assert output['result']['provider'] == 'nerdd' and output['result']['level'] == 'molecule'
    assert [r.url.params.get('page') for r in served.requests[1:]] == ['1', '2']


def test_echoed_input_text_is_the_identity_fallback(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'input_text': 'CC', 'prediction_1': 0.2}, {'mol_id': 99, 'input_text': 'C', 'prediction_1': 0.4}])}))
    output = poll('cyplebrity')
    assert {m['id']: m['properties']['cyp1a2_inhibition'] for m in output['result']['measurements']} == {
        'm1': 0.2, 'm0': 0.4}


def test_partial_results_keep_explicit_exclusions(served):
    served.respond(results_server({'status': 'completed'}, {1: page([{'mol_id': 0, 'probability': 0.8}])}))
    output = poll('np_scout')
    assert output['status'] == 'partial'
    assert properties_of(output) == {'np_likeness': 0.8}
    assert output['result']['exclusions'] == [{'id': 'm1', 'reason': 'No NERDD prediction returned'}]


def test_no_usable_predictions_fails_with_exclusions(served):
    served.respond(results_server({'status': 'completed'}, {1: page([{'mol_id': 0, 'probability': None}])}))
    output = poll('np_scout')
    assert output['status'] == 'failed'
    assert len(output['diagnostics']['details']['exclusions']) == 2


def test_pagination_that_never_ends_fails_instead_of_truncating(served):
    forever = {n: page([{'mol_id': 0, 'probability': 0.5}], more=True) for n in range(1, 100)}
    served.respond(results_server({'status': 'completed'}, forever))
    with pytest.raises(ValueError, match='bounds'):
        poll('np_scout')
    assert len(served.requests) == 1 + 2 + 5  # status, plus molecule count + 5 pages


def test_known_page_count_ends_the_read_without_a_trailing_probe(served):
    pages = {1: page([{'mol_id': 0, 'probability': 0.5}], more=True),
             2: page([{'mol_id': 1, 'probability': 0.6}], more=True)}
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2}, pages))
    assert poll('np_scout')['status'] == 'succeeded'
    assert len(served.requests) == 3


@pytest.mark.parametrize('pagination', [None, {}, {'next_url': None}])
def test_known_total_is_authoritative_even_if_next_link_is_missing(served, pagination):
    first_page = {'data': [{'mol_id': 0, 'probability': 0.4}]}
    if pagination is not None:
        first_page['pagination'] = pagination
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2}, {
        1: first_page, 2: page([{'mol_id': 1, 'probability': 0.6}])}))
    output = poll('np_scout')
    assert output['status'] == 'succeeded'
    assert properties_of(output, 1) == {'np_likeness': 0.6}
    assert len(served.requests) == 3


def test_incomplete_result_page_cannot_become_final_evidence(served):
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2}, {
        1: page([{'mol_id': 0, 'probability': 0.3}], more=True),
        2: {'data': [{'mol_id': 1, 'probability': 0.4}], 'pagination': {'is_incomplete': True}}}))
    assert poll('np_scout') == {'status': 'running'}


@pytest.mark.parametrize('where', ['status', 'module', 'page_job', 'row', 'page_number'])
def test_foreign_job_and_wrong_page_are_rejected(served, where):
    job = {'id': 'job-1', 'job_type': 'np-scout', 'status': 'completed'}
    row = {'mol_id': 0, 'job_id': 'job-1', 'probability': 0.4}
    body = {**page([row]), 'job': dict(job)}
    if where == 'status':
        job['id'] = 'another'
    elif where == 'module':
        job['job_type'] = 'cypstrate'
    elif where == 'page_job':
        body['job']['id'] = 'another'
    elif where == 'row':
        row['job_id'] = 'another'
    else:
        body['pagination']['page'] = 2
    served.respond(results_server(job, {1: body}))
    with pytest.raises(ValueError, match='identity|page'):
        poll('np_scout', count=1)


def test_result_metadata_can_supply_the_total_and_omitted_page_links(served):
    first = {'job': {'id': 'job-1', 'num_pages_total': 2}, 'data': [{'mol_id': 0, 'probability': 0.1}]}
    served.respond(results_server({'status': 'completed'}, {
        1: first, 2: page([{'mol_id': 1, 'probability': 0.2}])}))
    assert poll('np_scout')['status'] == 'succeeded'
    assert len(served.requests) == 3


@pytest.mark.parametrize('total,body', [
    (1, {'data': [], 'job': {'num_pages_total': 2}}),
    (True, page([])),
    (0, page([])),
    (8, page([])),  # Outside the independent bound of two inputs plus five pages.
    (None, {'data': []}),
    (None, {'data': [], 'pagination': []}),
    (None, {'data': [], 'pagination': {'next_url': False}}),
    (1, {'data': [], 'pagination': {'is_incomplete': 'false'}}),
])
def test_invalid_page_metadata_cannot_end_a_read_silently(served, total, body):
    served.respond(results_server({'status': 'completed', 'num_pages_total': total}, {1: body}))
    with pytest.raises(ValueError):
        poll('np_scout')


def test_empty_success_response_cannot_become_a_result(served):
    def respond(request):
        if request.url.path.endswith('/results'):
            return httpx.Response(200, content=b'')
        return httpx.Response(200, json={'status': 'completed'})
    served.respond(respond)
    with pytest.raises(ValueError, match='empty'):
        poll('np_scout')


@pytest.mark.parametrize('bound,limit,error', [
    ('MAX_RESPONSE_BYTES', 8, DiagnosticError),
    ('POLL_DEADLINE_SECONDS', -1, DiagnosticError),
    ('MAX_ROWS', 1, ValueError),
])
def test_result_bounds_protect_the_whole_read(served, monkeypatch, bound, limit, error):
    monkeypatch.setattr(remote, bound, limit)
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2}, {
        1: page([{'mol_id': 0, 'probability': 0.4}]), 2: page([{'mol_id': 1, 'probability': 0.5}])}))
    with pytest.raises(error):
        poll('np_scout')


def test_missing_first_page_of_a_completed_job_is_an_error_not_an_empty_result(served):
    served.respond(results_server({'status': 'completed'}, {}))
    with pytest.raises(DiagnosticError):
        poll('np_scout')


def test_missing_advertised_page_fails_instead_of_truncating(served):
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2},
                                  {1: page([{'mol_id': 0, 'probability': 0.5}], more=True)}))
    with pytest.raises(DiagnosticError):
        poll('np_scout')


def test_unknown_page_count_ends_on_the_first_missing_page(served):
    served.respond(results_server({'status': 'completed'}, {
        1: page([{'mol_id': 0, 'probability': 0.5}], more=True), 2: page([{'mol_id': 1, 'probability': 0.6}], more=True)}))
    assert poll('np_scout')['status'] == 'succeeded'


def test_malformed_result_pages_fail_instead_of_truncating(served):
    served.respond(results_server({'status': 'completed'}, {1: {'data': 'not-a-list'}}))
    with pytest.raises(ValueError):
        poll('np_scout')


# ------------------------------------------------------------------ module semantics

def cypstrate_row(**overrides):
    isozymes = ('1a2', '2a6', '2b6', '2c8', '2c9', '2c19', '2d6', '2e1', '3a4')
    return {'mol_id': 0, **{f'prediction_{iso}': 'Substrate' for iso in isozymes}, **overrides}


def test_cypstrate_encodes_labels_and_abstentions_are_missing(served):
    row = cypstrate_row(prediction_1a2='Non-substrate', prediction_3a4='No prediction')
    served.respond(results_server({'status': 'completed'}, {1: page([row])}))
    properties = properties_of(poll('cypstrate', count=1))
    assert properties['cyp1a2_substrate'] == 0.0 and properties['cyp2d6_substrate'] == 1.0
    assert 'cyp3a4_substrate' not in properties
    assert properties['cyp_substrate_coverage'] == 8.0
    # An abstention must never make an uncertain molecule look clean.
    assert 'cyp_substrate_count' not in properties


def test_cypstrate_count_requires_every_isozyme(served):
    served.respond(results_server({'status': 'completed'},
                                  {1: page([cypstrate_row(prediction_1a2='Non-substrate')])}))
    properties = properties_of(poll('cypstrate', count=1))
    assert properties['cyp_substrate_count'] == 8.0 and properties['cyp_substrate_coverage'] == 9.0


def test_fame3r_reduces_atoms_to_molecule_level(served):
    atoms = [{'mol_id': 0, 'atom_id': index, 'prediction': p, 'prediction_binary': flag}
             for index, (p, flag) in enumerate(((0.9, True), (0.1, False), (0.5, True)))]
    served.respond(results_server({'status': 'completed'}, {1: page(atoms)}))
    assert properties_of(poll('fame3r', count=1)) == {
        'som_max_probability': 0.9, 'som_mean_probability': pytest.approx(0.5), 'som_count': 2.0}


def test_awesom_adds_uncertainty_with_its_own_names(served):
    atoms = [{'mol_id': 0, 'atom_id': 0, 'prediction': 0.4, 'prediction_binary': True, 'total_uncertainty': 0.2},
             {'mol_id': 0, 'atom_id': 1, 'prediction': 0.2, 'prediction_binary': False, 'total_uncertainty': 0.4}]
    served.respond(results_server({'status': 'completed'}, {1: page(atoms)}))
    properties = properties_of(poll('awesom', count=1))
    assert properties['awesom_som_max_probability'] == 0.4 and properties['awesom_som_count'] == 1.0
    assert properties['awesom_total_uncertainty'] == pytest.approx(0.3)
    assert not any(name.startswith('som_') for name in properties)


@pytest.mark.parametrize('module_id,prefix', [('fame3r', ''), ('awesom', 'awesom_')])
def test_incomplete_flags_withhold_the_count_and_invalid_probabilities_are_omitted(served, module_id, prefix):
    rows = [{'mol_id': 0, 'atom_id': 0, 'prediction': 0.2, 'prediction_binary': False},
            {'mol_id': 0, 'atom_id': 1, 'prediction': 1.7, 'prediction_binary': None},
            {'mol_id': 0, 'atom_id': 2, 'prediction': True}]
    served.respond(results_server({'status': 'completed'}, {1: page(rows)}))
    assert properties_of(poll(module_id, count=1)) == {
        prefix + 'som_max_probability': 0.2, prefix + 'som_mean_probability': 0.2}


@pytest.mark.parametrize('atom_id', [0, -1, True, None, '1'])
def test_invalid_or_repeated_atom_identity_excludes_only_that_molecule(served, atom_id):
    first = {'mol_id': 0, 'atom_id': 0, 'prediction': 0.9, 'prediction_binary': True}
    rows = [first, {**first, 'atom_id': atom_id}, {**first, 'mol_id': 1}]
    served.respond(results_server({'status': 'completed'}, {1: page(rows)}))
    output = poll('fame3r')
    assert output['status'] == 'partial'
    assert [m['id'] for m in output['result']['measurements']] == ['m1']
    assert properties_of(output)['som_count'] == 1.0
    assert 'atom' in output['result']['exclusions'][0]['reason'].lower()


def test_atom_identity_is_unique_across_pages_and_scoped_to_the_molecule(served):
    atom = {'mol_id': 0, 'atom_id': 4, 'prediction': 0.5, 'prediction_binary': True}
    served.respond(results_server({'status': 'completed', 'num_pages_total': 2}, {
        1: page([atom], more=True), 2: page([atom, {**atom, 'mol_id': 1}])}))
    result = poll('awesom')
    assert result['status'] == 'partial'
    assert result['result']['exclusions'][0]['id'] == 'm0'
    assert properties_of(result)['awesom_som_count'] == 1.0


def test_numeric_atom_flags_and_uncertainty_have_separate_domains(served):
    rows = [{'mol_id': 0, 'atom_id': n, 'prediction': None, 'prediction_binary': flag,
             'total_uncertainty': uncertainty} for n, (flag, uncertainty) in enumerate([
                 (0, 1.2), (1, 1.6), (0, -1), (1, True), (1, 'nan')])]
    served.respond(results_server({'status': 'completed'}, {1: page(rows)}))
    assert properties_of(poll('awesom', count=1)) == {
        'awesom_som_count': 3, 'awesom_total_uncertainty': pytest.approx(1.4)}


def test_hitdexter_maps_native_fields(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, **{f'prediction_{n}': 0.1 * n for n in range(1, 7)}}])}))
    properties = properties_of(poll('hitdexter3', count=1))
    assert properties['promiscuity_risk'] == pytest.approx(0.6) and len(properties) == 7


def test_skin_doctor_preserves_class_p_values_without_normalizing(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'p_sens_class': '0.32', 'p_nonsens_class': 0.28}])}))
    assert properties_of(poll('skin_doctor_cp', count=1)) == {
        'skin_sensitization_p_value': 0.32, 'skin_nonsensitization_p_value': 0.28}


@pytest.mark.parametrize('bad', [True, False, -0.01, '1.01', 'inf', 'NaN', None])
def test_invalid_scores_cannot_bypass_bounds_or_complete_a_risk_score(served, bad):
    row = {'mol_id': 0, **{f'prediction_{n}': 0.4 for n in range(1, 7)}, 'prediction_1': bad}
    served.respond(results_server({'status': 'completed'}, {1: page([row])}))
    for name, component, aggregate in (
        ('cyplebrity', 'cyp1a2_inhibition', 'cyp_inhibition_risk'),
        ('hitdexter3', 'promiscuity_target_based', 'promiscuity_risk'),
    ):
        properties = properties_of(poll(name, count=1))
        assert component not in properties and aggregate not in properties
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'p_sens_class': bad, 'p_nonsens_class': 1.0, 'probability': bad},
        {'mol_id': 1, 'probability': 0.0}])}))
    assert properties_of(poll('skin_doctor_cp')) == {'skin_nonsensitization_p_value': 1.0}
    result = poll('np_scout')
    assert result['status'] == 'partial' and properties_of(result) == {'np_likeness': 0.0}


def test_contract_enforces_score_count_and_uncertainty_domains():
    schema = SCHEMA['properties']['measurements']['items']['properties']['properties']
    validator = Draft202012Validator(schema)
    for name in schema['properties']:
        if name.endswith(('_count', '_coverage')) or name == 'awesom_total_uncertainty':
            continue
        assert validator.is_valid({name: 0}) and validator.is_valid({name: 1})
        for value in (True, -0.1, 1.1):
            assert not validator.is_valid({name: value}), name
    assert not validator.is_valid({'cyp1a2_substrate': 0.4})
    assert not validator.is_valid({'cyp_substrate_count': 10})
    assert not validator.is_valid({'som_count': 0.5})
    assert validator.is_valid({'awesom_total_uncertainty': 1.2})


def test_nonfinite_and_missing_values_are_omitted_never_zero(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'prediction_1': 'NaN', 'prediction_2': None, 'prediction_3': 'n/a',
         'prediction_4': 0.25}])}))
    # Only one of five endpoints resolved: no risk aggregate may be derived from it.
    assert properties_of(poll('cyplebrity', count=1)) == {'cyp2d6_inhibition': 0.25}


def test_huge_integers_are_omitted_instead_of_crashing_the_poll(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'probability': 10 ** 400}, {'mol_id': 1, 'probability': 0.5}])}))
    output = poll('np_scout')
    assert output['status'] == 'partial' and output['result']['exclusions'][0]['id'] == 'm0'


def test_string_flags_are_parsed_and_an_unknown_flag_withholds_the_count(served):
    atoms = [{'mol_id': 0, 'atom_id': 0, 'prediction': 0.9, 'prediction_binary': 'False'},
             {'mol_id': 0, 'atom_id': 1, 'prediction': 0.8, 'prediction_binary': 'true'},
             {'mol_id': 0, 'atom_id': 2, 'prediction': 0.7, 'prediction_binary': 'maybe'}]
    served.respond(results_server({'status': 'completed'}, {1: page(atoms)}))
    assert 'som_count' not in properties_of(poll('fame3r', count=1))
    served.respond(results_server({'status': 'completed'}, {1: page(atoms[:2])}))
    assert properties_of(poll('fame3r', count=1))['som_count'] == 1.0


def test_cypstrate_with_nothing_resolved_is_excluded_not_measured(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0}, cypstrate_row(mol_id=1, prediction_1a2='No prediction', prediction_2a6=None)])}))
    output = poll('cypstrate')
    assert [m['id'] for m in output['result']['measurements']] == ['m1']
    assert output['result']['exclusions'] == [{'id': 'm0', 'reason': 'No NERDD prediction returned'}]
    served.respond(results_server({'status': 'completed'}, {1: page([{'mol_id': 0}])}))
    assert poll('cypstrate', count=1)['status'] == 'failed'


def test_an_echo_that_disagrees_with_mol_id_fails_the_batch(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'input_text': 'CC', 'input_smiles': 'CC', 'probability': 0.5}])}))
    with pytest.raises(ValueError, match='identity'):
        poll('np_scout')
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'input_text': ' C ', 'input_smiles': 'C', 'probability': 0.5}])}))
    assert properties_of(poll('np_scout')) == {'np_likeness': 0.5}


def test_unparseable_input_is_excluded_without_failing_its_batch(served):
    # Shape returned by the live service: numbering stays aligned, the echo is a placeholder.
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'input_text': 'C', 'input_smiles': 'C', 'probability': 0.4},
        {'mol_id': 1, 'input_text': 'user_input_1', 'input_smiles': None, 'probability': None},
        {'mol_id': 2, 'input_text': 'CCC', 'input_smiles': 'CCC', 'probability': 0.6}])}))
    output = poll('np_scout', count=3)
    assert output['status'] == 'partial'
    assert [(m['id'], m['properties']['np_likeness']) for m in output['result']['measurements']] == [
        ('m0', 0.4), ('m2', 0.6)]
    assert output['result']['exclusions'] == [{'id': 'm1', 'reason': 'No NERDD prediction returned'}]


@pytest.mark.parametrize('extra', [{}, {'input_smiles': None}])
def test_real_echoes_are_checked_even_without_parsed_smiles(served, extra):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'input_text': 'CC', 'probability': 0.92, **extra},
        {'mol_id': 1, 'input_text': 'C', 'probability': 0.17, **extra}])}))
    with pytest.raises(ValueError, match='identity'):
        poll('np_scout')


def test_unparsed_placeholder_never_becomes_a_score(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'input_text': 'user_input_0', 'input_smiles': None, 'probability': 0.99},
        {'mol_id': 1, 'input_text': 'CC', 'probability': 0.8}])}))
    output = poll('np_scout')
    assert output['status'] == 'partial'
    assert [m['id'] for m in output['result']['measurements']] == ['m1']
    assert [m['id'] for m in output['result']['exclusions']] == ['m0']


def test_np_scout_live_shape_preserves_the_exclusion_and_correct_identity(served):
    inputs = [{'id': 'ethanol', 'smiles': 'CCO'}, {'id': 'aspirin', 'smiles': 'CC(=O)Oc1ccccc1C(=O)O'}]
    reason = 'Molecular weight 46.04 out of range [150, 1500]'
    job = {'id': 'job-1', 'status': 'completed', 'job_type': 'np-scout', 'num_pages_total': 1}
    rows = [{'mol_id': 0, 'job_id': 'job-1', 'input_text': 'CCO', 'input_smiles': 'CCO',
             'probability': None, 'problems': [['invalid_weight', reason]]},
            {'mol_id': 1, 'job_id': 'job-1', 'input_text': inputs[1]['smiles'],
             'input_smiles': inputs[1]['smiles'], 'probability': 0.98, 'problems': []}]
    served.respond(results_server(job, {1: {'data': rows, 'job': job,
                                  'pagination': {'page': 1, 'is_incomplete': False, 'next_url': None}}}))
    output = remote.poll('job-1', {'module': 'np_scout', 'molecules': inputs}, context())
    assert output['status'] == 'partial'
    Draft202012Validator(SCHEMA).validate(output['result'])
    assert output['result']['measurements'] == [{**inputs[1], 'properties': {'np_likeness': 0.98}}]
    assert output['result']['exclusions'] == [{'id': 'ethanol', 'code': 'invalid_weight', 'reason': reason}]


def test_exclusion_diagnostics_are_bounded_and_survive_an_entirely_unusable_batch(served):
    problems = [None, ['invalid'], ['invalid_weight', 'Too\nsmall ' + '!' * 5000]]
    served.respond(results_server({'status': 'completed'}, {1: page([{'mol_id': 0, 'problems': problems}])}))
    output = poll('np_scout', count=1)
    assert output['status'] == 'failed'
    exclusion, = output['diagnostics']['details']['exclusions']
    assert exclusion['code'] == 'invalid_weight'
    assert exclusion['reason'].startswith('Too small') and len(exclusion['reason']) <= 256


def test_malformed_problem_records_cannot_replace_the_default_reason(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'problems': [['missing text', None], [' ', 'ignored'], ['only one field']]},
        {'mol_id': 1, 'probability': 0.5}])}))
    assert poll('np_scout')['result']['exclusions'] == [{'id': 'm0', 'reason': 'No NERDD prediction returned'}]


def test_non_text_echo_and_wrong_placeholder_index_are_rejected(served):
    for echo in (['C'], 'user_input_1'):
        served.respond(results_server({'status': 'completed'}, {1: page([
            {'mol_id': 0, 'input_text': echo, 'input_smiles': None, 'probability': 0.5}])}))
        with pytest.raises(ValueError, match='identity'):
            poll('np_scout')


def test_ambiguous_echo_without_mol_id_fails_the_batch(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'input_text': 'C', 'probability': 0.5}])}))
    payload = {'module': 'np_scout', 'molecules': [{'id': 'a', 'smiles': 'C'}, {'id': 'b', 'smiles': 'C'}]}
    with pytest.raises(ValueError, match='ambiguous'):
        remote.poll('job-1', payload, context())


def test_several_rows_for_one_molecule_fail_a_molecule_level_module(served):
    served.respond(results_server({'status': 'completed'}, {1: page([
        {'mol_id': 0, 'probability': 0.5}, {'mol_id': 0, 'probability': 0.6}])}))
    with pytest.raises(ValueError, match='several rows'):
        poll('np_scout')


def test_smiles_with_whitespace_cannot_shift_nerdd_numbering():
    validator = Draft202012Validator(MANIFEST['operations'][0]['input_schema'])
    for smiles in ('CC\nCC', 'CC name', ' C', 'CC\n'):
        assert list(validator.iter_errors({'module': 'np_scout', 'molecules': [{'id': 'a', 'smiles': smiles}]}))


# ------------------------------------------------------------- real durable runtime

def test_real_runtime_queues_without_contact_then_drives_each_job_to_completion(tmp_path, served):
    registry = SkillRegistry()
    digest = registry.install(PACKAGE)
    ledger = Ledger(tmp_path / 'jobs.sqlite')
    ledger.create_campaign('owned', 'alice', Budget(max_actions=3, max_units=3))
    bindings = {'nerdd': ServiceBinding(ENDPOINT)}
    jobs = JobManager(ledger, registry, services=bindings)
    executor = Executor(registry, ledger, services=bindings, jobs=jobs,
                        grants={'alice': {('nerdd', MANIFEST['version'], 'predict')}})
    submitted = iter(['job-a', 'job-b'])
    def respond(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'id': next(submitted)})
        if request.url.path.endswith('/results'):
            count = 50 if 'job-a' in request.url.path else 1
            return httpx.Response(200, json=page([{'mol_id': n, 'probability': 0.5} for n in range(count)]))
        return httpx.Response(200, json={'status': 'completed'})
    served.respond(respond)
    inputs = {'module': 'np_scout', 'molecules': [{'id': f'm{n}', 'smiles': 'C'} for n in range(51)]}
    action = Action(campaign_id='owned', action_id='predict', skill_id='nerdd', skill_version=MANIFEST['version'],
                    skill_digest=digest, operation_id='predict', inputs=inputs)
    receipt = executor.execute(action, owner='alice')
    assert served.requests == []
    assert receipt['kind'] == 'remote_batch' and len(receipt['jobs']) == 2
    for job in receipt['jobs']:
        assert jobs.drive('owned', job['job_id'], 'alice')['status'] == 'running'
        with ledger.connect() as db:
            db.execute('UPDATE remote_jobs SET next_poll=0 WHERE id=?', (job['job_id'],))
        finished = jobs.drive('owned', job['job_id'], 'alice')
        assert finished['status'] == 'succeeded'
        Draft202012Validator(SCHEMA).validate(finished['result'])
    assert [request.method for request in served.requests].count('POST') == 2


def test_campaign_resumes_and_cites_both_chunks_with_exclusion_reasons(tmp_path, served):
    from sable_runtime.campaigns import CampaignService
    from test_agent import ScriptedModel, decision

    registry = SkillRegistry()
    registry.install(PACKAGE)
    bindings = {'nerdd': ServiceBinding(ENDPOINT)}
    assert not registry.available()
    path = tmp_path / 'campaign.sqlite'

    def open_service(now):
        service = CampaignService(Ledger(path), registry, registry.available(bindings), services=bindings)
        service.jobs.clock = lambda: now
        return service

    service = open_service(1000)
    campaign = service.create('alice', 'Compare NP-Scout scores and explain exclusions.')['id']
    inputs = {'module': 'np_scout', 'molecules': molecules(51)}
    model = ScriptedModel([
        decision('load_skill', skill_id='nerdd'),
        decision('execute_operation', skill_id='nerdd', operation_id='predict', inputs=inputs),
        decision('finish', summary='50 predictions were available. m0 was outside the weight range.',
                 evidence=['turn-2']),
    ])
    service.advance(campaign, 'alice', model)
    queued = service.advance(campaign, 'alice', model)
    assert queued['status'] == 'waiting_jobs' and not served.requests
    first, second = [job['id'] for job in queued['jobs']]
    remote_ids = iter(['chunk-a', 'chunk-b'])

    def respond(request):
        if request.method == 'POST':
            return httpx.Response(200, json={'id': next(remote_ids)})
        if not request.url.path.endswith('/results'):
            return httpx.Response(200, json={'status': 'completed'})
        if 'chunk-b' in request.url.path:
            return httpx.Response(200, json=page([{'mol_id': 0, 'job_id': 'chunk-b', 'probability': 0.0}]))
        rows = [{'mol_id': n, 'job_id': 'chunk-a', 'probability': 0.4} for n in range(1, 50)]
        rows.append({'mol_id': 0, 'job_id': 'chunk-a', 'problems': [['invalid_weight', 'Too light']]})
        return httpx.Response(200, json=page(rows))

    served.respond(respond)
    for job_id in [first, second]:
        service.job_operation(campaign, job_id, 'alice', 'poll')
    resumed = open_service(1006)
    waiting = resumed.job_operation(campaign, second, 'alice', 'poll')
    assert waiting['status'] == 'waiting_jobs' and waiting['results']['turn-2']['kind'] == 'remote_batch'
    ready = resumed.job_operation(campaign, first, 'alice', 'poll')
    result = ready['results']['turn-2']
    assert result['kind'] == 'remote_batch_result' and not result['failures']
    rows = {m['id']: m['properties'] for batch in result['results'] for m in batch['measurements']}
    assert len(rows) == 50 and rows['m50']['np_likeness'] == 0.0 and 'm0' not in rows
    assert [e for batch in result['results'] for e in batch['exclusions']] == [
        {'id': 'm0', 'code': 'invalid_weight', 'reason': 'Too light'}]
    final = resumed.advance(campaign, 'alice', model)
    assert final['status'] == 'completed' and final['report']['evidence'] == ['turn-2']
    assert final['metrics']['tool_actions'] == 1
    assert sum(r.method == 'POST' for r in served.requests) == 2

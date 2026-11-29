"""Experimental, fail-closed fixture evaluator; never controls release publication."""
import re

from tooling.ci.selected_test_results import compare, InvalidEvidence

SHA = re.compile(r'^[0-9a-f]{40}$')
SERVICES = {'core', 'runner', 'web', 'analytics'}


def evaluate(plan, bundles, candidate_sha, *, allowed_selectors=frozenset(), changed_paths=()):
    """Check v1 plan and compare every group. Callers supply independently reviewed rules.

    This fixture interface does not validate raw report files or authorize a release.
    """
    if not isinstance(plan, dict) or plan.get('schema_version') != '1':
        raise InvalidEvidence('invalid plan schema')
    if not isinstance(candidate_sha, str) or not SHA.fullmatch(candidate_sha) or plan.get('candidate_sha') != candidate_sha:
        raise InvalidEvidence('stale or invalid candidate')
    if not isinstance(plan.get('base_sha'), str) or not SHA.fullmatch(plan['base_sha']):
        raise InvalidEvidence('base SHA unavailable or invalid')
    if not isinstance(plan.get('rules_version'), str) or not plan['rules_version']:
        raise InvalidEvidence('invalid rules version')
    if plan.get('event') not in ('pr', 'push') or plan.get('mode') not in ('selected', 'full'):
        raise InvalidEvidence('invalid event or mode')
    groups = plan.get('groups')
    if not isinstance(groups, list) or not isinstance(bundles, list):
        raise InvalidEvidence('groups and evidence must be arrays')
    if not groups:
        if (plan['mode'] != 'selected' or not isinstance(plan.get('empty_reason'), str)
                or not plan['empty_reason'].strip() or not changed_paths or bundles
                or any(not isinstance(p, str) or not p.startswith('docs/') or not p.endswith('.md')
                       or p.startswith('docs/multicourse/') or '..' in p.split('/') for p in changed_paths)):
            raise InvalidEvidence('empty plan lacks independently verified docs-only scope')
        return []
    if plan.get('empty_reason') is not None:
        raise InvalidEvidence('nonempty plan has empty reason')
    evidence = {}
    for bundle in bundles:
        if not isinstance(bundle, dict) or not isinstance(bundle.get('context'), dict):
            raise InvalidEvidence('invalid evidence bundle')
        context = bundle['context']
        key = (context.get('service'), context.get('group_id'))
        if any(not isinstance(value, str) or not value for value in key):
            raise InvalidEvidence('invalid evidence group identity')
        if key in evidence:
            raise InvalidEvidence('duplicate evidence group')
        evidence[key] = bundle
    seen, verdicts = set(), []
    for group in groups:
        if not isinstance(group, dict) or group.get('service') not in SERVICES:
            raise InvalidEvidence('invalid service group')
        key = (group['service'], group.get('group_id'))
        if not isinstance(key[1], str) or not key[1] or key in seen:
            raise InvalidEvidence('missing or duplicate group ID')
        seen.add(key)
        if type(group.get('required')) is not bool or not group['required']:
            raise InvalidEvidence('unsupported optional group')
        selector = group.get('selector')
        if (not isinstance(selector, dict) or selector.get('type') not in ('ids', 'discovery')
                or not isinstance(selector.get('values'), list) or not selector['values']
                or any(not isinstance(x, str) or not x for x in selector['values'])
                or len(set(selector['values'])) != len(selector['values'])
                or any((key[0], key[1], selector['type'], x) not in allowed_selectors for x in selector['values'])):
            raise InvalidEvidence('unknown or invalid selector')
        if not isinstance(group.get('environment'), str) or not group['environment']:
            raise InvalidEvidence('missing environment')
        reasons = group.get('reasons')
        if (not isinstance(reasons, list) or not reasons or any(
                not isinstance(item, dict) or not isinstance(item.get('path'), str) or not item['path']
                or not isinstance(item.get('reason'), str) or not item['reason'] for item in reasons)):
            raise InvalidEvidence('missing group reasons')
        expansion = group.get('expansion')
        if (not isinstance(expansion, dict) or any(not isinstance(expansion.get(field), str)
                                                   or not expansion[field] for field in ('scope', 'reason'))):
            raise InvalidEvidence('invalid group expansion')
        if key not in evidence:
            raise InvalidEvidence('missing group evidence')
        bundle = evidence[key]
        if selector['type'] == 'ids':
            planned = bundle.get('planned')
            if (not isinstance(planned, dict) or not isinstance(planned.get('ids'), list)
                    or any(not isinstance(item, str) for item in planned['ids'])
                    or sorted(selector['values']) != sorted(planned['ids'])):
                raise InvalidEvidence('ID selector differs from planned IDs')
        context = bundle['context']
        if any(not isinstance(context.get(profile), dict)
               or context[profile].get('environment') != group['environment'] for profile in ('selected', 'wide')):
            raise InvalidEvidence('group/evidence environment mismatch')
        for field in ('candidate_sha', 'base_sha', 'rules_version'):
            if context.get(field) != plan.get(field):
                raise InvalidEvidence('plan/evidence ' + field + ' mismatch')
        try:
            verdict = compare(*(bundle[field] for field in ('context', 'expected', 'planned', 'selected', 'wide')))
        except (KeyError, TypeError) as exc:
            raise InvalidEvidence('missing evidence input') from exc
        if verdict['status'] != 'success':
            raise InvalidEvidence('comparison rejected: ' + ', '.join(verdict['categories']))
        verdicts.append(verdict)
    if set(evidence) != seen:
        raise InvalidEvidence('unexpected group evidence')
    return verdicts

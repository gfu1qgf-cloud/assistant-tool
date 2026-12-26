"""Explicit, snapshot-checked retries of confirmed failures."""
from .safety_repair import active, moderation_blocked


def completion_target(job):
    """No running/unknown/receipt-recovery jobs may turn into paid retries."""
    if active(job):
        return None
    plan = job.get('planning')
    if plan and plan['state'] != 'done':
        if (job['status'] == 'planning_failed' and plan['state'] == 'failed' and not job['attempts']
                and all(chunk['state'] in ('done', 'failed') for chunk in plan['chunks'])
                and (not plan['batches'] or plan['batches'][-1]['state'] == 'finished')):
            failed = [[chunk['id'], chunk['token']] for chunk in plan['chunks'] if chunk['state'] == 'failed']
            if failed:
                return {'id': job['id'], 'planning_chunks': failed}
        return None
    if job['status'] not in ('partial', 'failed', 'cancelled'):
        return None
    attempt = job['attempts'][-1] if job['attempts'] else None
    if not attempt or attempt['state'] != 'finished':
        return None
    if attempt.get('mode', 'batch') != job['spec'].get('mode', 'batch'):
        return None
    # Settled batches contain only definite successes/failures. Inconsistent
    # records must be checked, not silently converted into new billable calls.
    if any(item['status'] not in ('done', 'failed') for item in job['items']):
        return None
    missing = [item['id'] for item in job['items'] if item['status'] == 'failed' and
               not (moderation_blocked(item) and item.get('safety_repair'))]
    if not missing:
        return None
    return {'id': job['id'], 'attempt': attempt['token'], 'item_ids': missing}


def completion_targets(jobs):
    return [target for job in jobs if (target := completion_target(job)) is not None]

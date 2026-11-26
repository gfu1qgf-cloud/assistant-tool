"""Checkbox render intent, independent of table selection and task contents."""
def pending_selection(plans, profile_id):
    return next((plan for plan in plans if plan.get('profile_id') == profile_id
                 and plan.get('status') in {'staged', 'submitted'}), None)


def checked(job, plans=(), profile_id=''):
    return checked_in_plan(job, pending_selection(plans, profile_id))


def checked_in_plan(job, pending):
    if 'render_checked' in job:
        return bool(job['render_checked'])
    if pending:
        if 'known_ids' in pending and job['id'] not in pending['known_ids']:
            return job.get('status')!='已完成'
        return job['id'] in pending['ids']
    return job.get('status')!='已完成'


def index_plan(plan):
    indexed = {**plan, 'ids': set(plan['ids'])}
    if 'known_ids' in plan:
        indexed['known_ids'] = set(plan['known_ids'])
    return indexed


def identifiers(state):
    pending = pending_selection(state.get('render_plans', ()), state.get('active_profile', ''))
    if pending:
        pending = index_plan(pending)
    return [job['id'] for job in state.get('jobs', []) if checked_in_plan(job, pending)]

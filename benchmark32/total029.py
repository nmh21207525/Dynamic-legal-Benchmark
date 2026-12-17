"""Verbatim original 029 scoring/formal.py::_total. Checked during installation."""

def _total(snapshot, grade, mode):
    objective = snapshot['objective']
    objective_ready = all(x.get('status') == 'scored' for x in objective)
    op = sum(x['score'] for x in objective if x.get('status') == 'scored')
    om = sum(x['max_points'] for x in objective)
    subjective = grade['items']
    sp = sum(x['score'] for x in subjective)
    sm = sum(x['max_points'] for x in subjective)
    penalty_policy = snapshot['rubric'].get('penalty_policy', {})
    penalty = 0
    if penalty_policy.get('primary_model_penalties') is True:
        penalty = sum(penalty_policy['severity_points'][e['category']] for e in grade['severe_errors'])
        if penalty_policy.get('cap') is not None:
            penalty = min(penalty, penalty_policy['cap'])
    possible = om + sm if mode == 'combined_rubric' else sm
    raw = op + sp if mode == 'combined_rubric' else sp
    points = max(0, raw - penalty)
    return {'status': 'completed' if objective_ready else 'objective_pending',
            'points': points if objective_ready else None, 'possible': possible,
            'percent': round(100 * points / possible, 6) if objective_ready and possible else None,
            'objective_points': op if objective_ready else None, 'objective_possible': om,
            'subjective_points': sp, 'subjective_possible': sm, 'penalty_points': penalty,
            'penalty_affects_score': penalty_policy.get('primary_model_penalties') is True,
            'objective_items': objective, 'subjective_items': subjective,
            'severe_errors': grade['severe_errors'], 'na_items': snapshot['na']}

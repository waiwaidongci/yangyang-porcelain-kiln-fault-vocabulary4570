"""Source cards (出处卡) are atomic bundles of manual lines.

A card is identified by the ``reference`` label carried by every source line
printed on it ("North kiln slab 31").  The several lines of one card are
admitted and withdrawn together: a card set is a selection of whole cards,
never a cherry-picked subset of a card, and the compiled field vocabulary may
only reuse defect/action pairs that the selected card lines actually carry.

The closure planner searches feasible card sets (those whose overlay prescribes
at most one defect/action at every temperature point), scores each set by the
per-context Celsius coverage union and by the number of checked-out trays whose
recorded action would be lost, and applies the workshop preference rules:

* fewer recalled trays without losing coverage wins;
* more covered temperature without more recalls wins;
* when coverage and recalls genuinely trade off, the service makes a
  deterministic choice (coverage first, then fewer recalls, then fewer cards
  and stable card labels).
"""
from fractions import Fraction
from itertools import combinations

from . import semantics


def card_label(row):
    return row.get('card') or row.get('card_id') or row.get('source_card') or row.get('reference') or 'unreferenced-card'


def group_cards(rows):
    """Return an ordered mapping ``card label -> [record, ...]``."""
    cards = {}
    order = []
    for row in rows:
        label = card_label(row)
        if label not in cards:
            cards[label] = []
            order.append(label)
        cards[label].append(row)
    return {label: cards[label] for label in order}


def rows_for(cards, labels):
    selected = []
    for label in labels:
        selected.extend(cards[label])
    return selected


def feasibility_issues(rows):
    """Conflict segments remaining after selecting the given lines."""
    _, issues = semantics.diagnose(rows)
    return issues


def is_feasible(rows):
    return not feasibility_issues(rows)


def merged_intervals(intervals):
    """Merge half-open intervals into disjoint sorted ``[lo, hi]`` Fractions."""
    return semantics.union_intervals(intervals)


def width_number(value):
    return semantics.width_label(value)


def coverage_by_context(rows):
    """Union temperature width per ``term/phase/actual atmosphere``.

    Generic ``any`` atmosphere clauses count under both actual atmospheres.
    Overlapping or tiled intervals are merged so one physical degree is counted
    exactly once inside a context.
    """
    buckets = {}
    for row in rows:
        key = (row['term'], row['phase'])
        for gas in semantics.GASES[:-1]:
            if row['atmosphere'] in ('any', gas):
                buckets.setdefault((key[0], key[1], gas), []).append(
                    (Fraction(row['first_c']), Fraction(row['last_c'])))
    report = {}
    for (term, phase, gas), intervals in sorted(buckets.items()):
        merged = merged_intervals(intervals)
        width = sum((hi - lo for lo, hi in merged), Fraction(0))
        key = f'{term}/{phase}/{gas}'
        report[key] = {
            'key': key, 'term': term, 'phase': phase, 'atmosphere': gas,
            'width_c': width_number(width), 'width_exact': str(width),
            'segments_c': [[str(lo), str(hi)] for lo, hi in merged],
            'segment_count': len(merged),
        }
    return report


def coverage_total(coverage):
    return sum((Fraction(item['width_exact']) for item in coverage.values()), Fraction(0))


def order_prescription(selected_rows, order):
    """Prescribed ``(meaning, action)`` for a retrieval order under a card set.

    Returns ``(pair_or_None, outcome, matches)``.  A feasible card set never
    yields competing pairs inside one precise context; omitted context is still
    evaluated with the same lookup semantics as the word query.
    """
    query_data = order.get('query') or {}
    prepared = semantics.query(query_data)
    response = semantics.search(selected_rows, prepared)
    pairs = sorted({(match['meaning'], match['action']) for match in response['matches']})
    if len(pairs) == 1:
        return pairs[0], response['outcome'], response['matches']
    return None, response['outcome'], response['matches']


def reconcile(rows, orders):
    """Classify every retrieval order against the compiled card vocabulary."""
    tray_rows = []
    recalled = []
    for order in orders:
        pair, outcome, matches = order_prescription(rows, order)
        recorded_action = order.get('recorded_action')
        recorded_meaning = order.get('recorded_meaning')
        prescribed_action = pair[1] if pair else None
        prescribed_meaning = pair[0] if pair else None
        action_applies = recorded_action is not None and prescribed_action == recorded_action
        meaning_matches = recorded_meaning is None or prescribed_meaning == recorded_meaning
        applies = action_applies and meaning_matches
        entry = {
            'order_id': order['order_id'], 'tray_id': order['tray_id'],
            'case_id': order.get('case_id'), 'sequence': order.get('sequence'),
            'term': order.get('term'), 'phase': order.get('phase'),
            'atmosphere': order.get('atmosphere'),
            'temperature_c': order.get('temperature_c'),
            'temperature_label': order.get('temperature_label'), 'unit': order.get('unit', 'C'),
            'recorded_action': recorded_action, 'recorded_meaning': recorded_meaning,
            'prescribed_action': prescribed_action, 'prescribed_meaning': prescribed_meaning,
            'outcome_at_pickup': order.get('outcome'), 'outcome_under_selection': outcome,
            'action_applies': action_applies, 'meaning_matches': meaning_matches,
            'applies': applies,
            'has_return_order': bool(order.get('return_id')),
            'return_id': order.get('return_id'),
        }
        tray_rows.append(entry)
        if not applies:
            recalled.append(entry)
    return tray_rows, recalled


def evaluate_labels(labels, cards, orders):
    """Score one whole-card selection."""
    labels = tuple(sorted(labels))
    rows = rows_for(cards, labels)
    issues = feasibility_issues(rows)
    coverage = coverage_by_context(rows)
    tray_rows, recalled = reconcile(rows, orders) if not issues else ([], [])
    recalled_trays = sorted({item['tray_id'] for item in recalled})
    return {
        'cards': list(labels), 'card_count': len(labels),
        'feasible': not issues, 'conflicts': issues,
        'coverage': coverage,
        'coverage_by_context': {key: item['width_c'] for key, item in coverage.items()},
        'coverage_total_c': width_number(coverage_total(coverage)),
        'coverage_total_exact': str(coverage_total(coverage)),
        'trays': tray_rows, 'recalled': recalled,
        'recall_count': len(recalled), 'recalled_order_ids': [item['order_id'] for item in recalled],
        'recalled_tray_ids': recalled_trays, 'recalled_tray_count': len(recalled_trays),
    }


def _rank_key(metric):
    # Coverage first (the field sheet must keep the widest usable temperature
    # range), then fewest tray recalls, then simplest stable card set.
    return (-Fraction(metric['coverage_total_exact']), metric['recall_count'],
            metric['card_count'], tuple(metric['cards']))


def _dominates(better, worse):
    """Pareto dominance under the two workshop objectives.

    ``better`` improves recall or coverage strictly while never worsening the
    other objective (coverage compared componentwise as well as in total).
    """
    b_cov = better['coverage_by_context']
    w_cov = worse['coverage_by_context']
    keys = set(b_cov) | set(w_cov)
    cov_ge = all(Fraction(str(b_cov.get(key, 0))) >= Fraction(str(w_cov.get(key, 0))) for key in keys)
    cov_strict = any(Fraction(str(b_cov.get(key, 0))) > Fraction(str(w_cov.get(key, 0))) for key in keys)
    rec_le = better['recall_count'] <= worse['recall_count']
    rec_strict = better['recall_count'] < worse['recall_count']
    return cov_ge and rec_le and (cov_strict or rec_strict)


def optimize(cards, orders, candidate_groups=None, max_candidates=20):
    """Return ``(selected_metric, ranked_metrics, policy, meta)`` for closure."""
    labels = list(cards.keys())
    groups = []
    if candidate_groups:
        seen = set()
        for group in candidate_groups:
            normalized = sorted(group)
            unknown = [label for label in normalized if label not in cards]
            if unknown:
                from ..errors import ServiceError
                raise ServiceError(422, 'unknown_source_card',
                                   f'Card not present in the published manual: {unknown[0]}')
            key = tuple(normalized)
            if key not in seen:
                seen.add(key)
                groups.append(normalized)
        enumeration = groups
        policy = 'provided_card_groups'
    else:
        if len(labels) <= 14:
            enumeration = [list(combo) for size in range(len(labels) + 1)
                           for combo in combinations(labels, size)]
        else:
            enumeration = [[]] + [[label] for label in labels] + [labels]
        policy = 'exhaustive_card_subsets' if len(labels) <= 14 else 'bounded_card_search'

    metrics = [evaluate_labels(group, cards, orders) for group in enumeration]
    feasible = [metric for metric in metrics if metric['feasible']]
    if not feasible:
        # Even the full manual overlay conflicts; nothing can be activated as a
        # single-vocabulary sheet without a corrected source edition.
        ranked = sorted(metrics, key=lambda m: (not m['feasible'], m['card_count']))
        return None, ranked[:max_candidates], policy, {
            'frontier': [], 'enumerated': len(metrics), 'feasible_count': 0,
            'selection_rule': 'max_coverage_then_min_recalls_then_fewest_cards',
        }

    ranked = sorted(feasible, key=_rank_key)
    selected = ranked[0]
    frontier = [metric for metric in ranked
                if not any(_dominates(other, metric) for other in ranked if other is not metric)]
    return selected, ranked[:max_candidates], policy, {
        'frontier': [{'cards': m['cards'], 'coverage_total_c': m['coverage_total_c'],
                      'recall_count': m['recall_count']} for m in frontier],
        'enumerated': len(metrics),
        'feasible_count': len(feasible),
        'selection_rule': 'max_coverage_then_min_recalls_then_fewest_cards',
    }

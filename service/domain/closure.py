"""Repair-order closure with whole-card selection and tray reconciliation.

Two closure routes share the card/tray reconciliation in
:mod:`service.domain.trays`:

* ``resolve-repair-case`` keeps the original strict integrity gate: a
  subsequent clear report at the current generation is required (the demo
  correction flow).  The card readback is attached to the resolved case.
* ``close-repair-order`` (and the same ``resolve-repair-case`` call without a
  ``report``) performs the card-led closure: the service selects a feasible
  whole-card vocabulary itself, enforces the return-review-order gate and
  marks the repair case closed with the readback.

The whole closure runs in the Application's single write transaction, so a
missing return-review order rolls the case closure back as well.
"""
from . import intake, trays, verify
from ..errors import ServiceError
import json


def _flatten(readback):
    result = {}
    for key in ('scope', 'generation', 'selected_cards', 'cards_selected', 'card_count',
                'selection_policy', 'coverage', 'coverage_summary', 'coverage_by_context',
                'coverage_widths', 'coverage_celsius', 'coverage_widths_celsius',
                'coverage_total_celsius', 'covered_contexts',
                'recalled_trays', 'recalled_sample_trays', 'trays_to_recall', 'trays_to_return',
                'recalled_orders', 'recall_orders', 'recall_count',
                'missing_return_orders', 'return_orders', 'closure_ready',
                'fence_sequence', 'vocabulary', 'field_vocabulary', 'entries',
                'trays', 'usual_return_trays', 'return_as_usual', 'order_count'):
        if key in readback:
            result[key] = readback[key]
    return result


def resolve_repair_case(db, data):
    if data.get('report') is None:
        return close_repair_order(db, data)
    base = verify.finish_case(db, data)
    readback = trays.settle(db, data)
    result = dict(base)
    result['closure'] = readback
    result.update(_flatten(readback))
    result['closed_with_card_selection'] = True
    return result


def close_repair_order(db, data):
    case_id = intake.identifier(data.get('case'), 'case')
    case = db.execute('SELECT * FROM repair_case WHERE case_id=?', (case_id,)).fetchone()
    if case is None:
        raise ServiceError(404, 'case_missing', 'Repair case was not found')
    reason = intake.text(data.get('resolution') or 'Service-selected source cards close the repair order',
                         'resolution', 300)

    if case['closed_report'] is not None:
        if case['resolution'] == reason:
            readback_row = db.execute('SELECT readback FROM repair_closure WHERE case_id=?', (case_id,)).fetchone()
            readback = json.loads(readback_row['readback']) if readback_row else {}
            return {'case': case_id, 'status': 'resolved', 'report': case['closed_report'],
                    'replayed_closure': True, 'closure': readback, **_flatten(readback)}
        raise ServiceError(409, 'case_closed', 'Repair case already has a different resolution')

    readback = trays.settle(db, data)
    # Prefer a current clear report for the same scope/rule as the closure
    # evidence; otherwise reference the report the case was opened from.
    report_id = case['report_id']
    head = db.execute('SELECT COALESCE(MAX(generation),0) FROM import_commit').fetchone()[0]
    current = db.execute('''SELECT id FROM integrity_report
                            WHERE scope=(SELECT scope FROM integrity_report WHERE id=?)
                              AND rule=? AND generation=? AND status='clear'
                            ORDER BY id DESC LIMIT 1''',
                         (case['report_id'], verify.semantics.INVARIANT, head)).fetchone()
    if current is not None:
        report_id = current['id']
    db.execute('UPDATE repair_case SET closed_report=?, resolution=? WHERE case_id=?',
               (report_id, reason, case_id))
    result = {'case': case_id, 'status': 'resolved', 'report': report_id,
              'closure': readback, 'closed_with_card_selection': True}
    result.update(_flatten(readback))
    return result

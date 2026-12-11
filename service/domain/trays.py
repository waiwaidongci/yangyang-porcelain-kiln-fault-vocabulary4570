"""Sample trays (样盘), retrieval orders (调阅单) and return-review orders (返查单).

A retrieval order is cut when a reading-room collector takes a physical sample
tray: it freezes the word query, the published generation and the review
action the tray had accepted at that moment.  The record is immutable and can
be read back by the original order number even after a repair closure changes
the effective vocabulary.

Closure reconciles every order actually taken before the closure transaction
takes effect against the service-selected whole-card vocabulary:

* an order whose recorded action is still prescribed is handed back normally;
* an order whose action disappeared must be covered by a return-review order
  (返查单) before the repair case can close;
* issuing return-review orders is idempotent per retrieval order, so retries
  never call the same tray back twice.

Because every dispatch runs in one ``BEGIN IMMEDIATE`` transaction, the closure
fence sequence orders checkouts against closure atomically: a checkout that
committed first is visible and counted; one that acquires the write lock after
closure is not part of this closure.
"""
import json

from ..codec import encode
from ..errors import ServiceError
from . import cards as cards_mod
from . import intake, projection, semantics


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS sample_tray(
        tray_id TEXT PRIMARY KEY, note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS retrieval_order(
        order_id TEXT PRIMARY KEY,
        tray_id TEXT NOT NULL,
        case_id TEXT,
        scope TEXT NOT NULL,
        term TEXT NOT NULL,
        phase TEXT,
        atmosphere TEXT,
        temperature_label TEXT NOT NULL,
        unit TEXT NOT NULL DEFAULT 'C',
        temperature_c TEXT NOT NULL,
        generation INTEGER NOT NULL,
        outcome TEXT NOT NULL,
        action TEXT,
        meaning TEXT,
        candidates TEXT NOT NULL,
        query TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'held',
        sequence INTEGER NOT NULL,
        taken_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS retrieval_order_tray ON retrieval_order(tray_id)')
    db.execute('CREATE INDEX IF NOT EXISTS retrieval_order_scope ON retrieval_order(scope, sequence)')
    db.execute('''CREATE TABLE IF NOT EXISTS return_review_order(
        return_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL UNIQUE REFERENCES retrieval_order(order_id),
        tray_id TEXT NOT NULL,
        case_id TEXT,
        action TEXT,
        reason TEXT NOT NULL,
        examiner TEXT,
        sequence INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS repair_closure(
        case_id TEXT PRIMARY KEY REFERENCES repair_case(case_id),
        scope TEXT NOT NULL,
        generation INTEGER NOT NULL,
        fence_sequence INTEGER NOT NULL,
        selected_cards TEXT NOT NULL,
        plan TEXT NOT NULL,
        readback TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS ledger_sequence(
        name TEXT PRIMARY KEY, next_value INTEGER NOT NULL
    ) WITHOUT ROWID''')


def pick(data, *names, default=None):
    for name in names:
        if isinstance(data, dict) and name in data and data[name] is not None:
            return data[name]
    return default


def next_sequence(db, name='ledger'):
    db.execute('''INSERT INTO ledger_sequence(name,next_value) VALUES(?,1)
                  ON CONFLICT(name) DO UPDATE SET next_value=next_value+1''', (name,))
    return db.execute('SELECT next_value FROM ledger_sequence WHERE name=?', (name,)).fetchone()[0]


def _optional_identifier(value, field):
    if value is None:
        return None
    return intake.identifier(value, field)


def _order_to_dict(row, return_row=None):
    candidates = json.loads(row['candidates']) if row['candidates'] else []
    query = json.loads(row['query']) if row['query'] else {}
    result = {
        'order_id': row['order_id'], 'slip_id': row['order_id'], 'retrieval_id': row['order_id'],
        'tray_id': row['tray_id'], 'sample_tray': row['tray_id'],
        'case_id': row['case_id'],
        'scope': row['scope'], 'term': row['term'], 'normalized_term': row['term'],
        'phase': row['phase'], 'atmosphere': row['atmosphere'],
        'temperature': row['temperature_label'], 'temperature_label': row['temperature_label'],
        'temp': row['temperature_label'], 'unit': row['unit'],
        'temperature_c': row['temperature_c'],
        'generation': row['generation'], 'outcome': row['outcome'],
        'action': row['action'], 'review_action': row['action'],
        'accepted_action': row['action'], 'recorded_action': row['action'],
        'meaning': row['meaning'], 'canonical_defect': row['meaning'],
        'recorded_meaning': row['meaning'],
        'candidates': candidates, 'query': query,
        'status': row['status'], 'sequence': row['sequence'], 'taken_at': row['taken_at'],
        'return_id': return_row['return_id'] if return_row is not None else None,
    }
    if return_row is not None:
        result['return_review_order'] = dict(return_row)
    return result


def _fetch_order(db, order_id):
    return db.execute('SELECT * FROM retrieval_order WHERE order_id=?', (order_id,)).fetchone()


def _return_for_order(db, order_id):
    return db.execute('SELECT * FROM return_review_order WHERE order_id=?', (order_id,)).fetchone()


def _resolve_scope(db, data, case_id=None):
    scope = pick(data, 'scope')
    if scope is not None:
        return intake.identifier(scope, 'scope')
    if case_id is not None:
        case = db.execute('SELECT report_id FROM repair_case WHERE case_id=?', (case_id,)).fetchone()
        if case is None:
            raise ServiceError(404, 'case_missing', 'Repair case was not found')
        report = db.execute('SELECT scope FROM integrity_report WHERE id=?', (case['report_id'],)).fetchone()
        if report is not None:
            return report['scope']
    raise ValueError('scope is required when no repair case is linked')


def _load_orders(db, scope, case_id=None, before_sequence=None):
    sql = 'SELECT * FROM retrieval_order WHERE scope=?'
    params = [scope]
    if case_id is not None:
        sql += ' AND (case_id IS NULL OR case_id=?)'
        params.append(case_id)
    if before_sequence is not None:
        sql += ' AND sequence < ?'
        params.append(before_sequence)
    sql += ' ORDER BY sequence'
    rows = db.execute(sql, params).fetchall()
    views = []
    for row in rows:
        views.append(_order_to_dict(row, _return_for_order(db, row['order_id'])))
    return views


def _insert_return(db, order_row, reason, return_id=None, examiner=None, case_id=None):
    existing = _return_for_order(db, order_row['order_id'])
    if existing is not None:
        return existing, False
    if return_id is None:
        return_id = f"return-{order_row['order_id']}"
    else:
        return_id = intake.identifier(return_id, 'return_id')
    if db.execute('SELECT 1 FROM return_review_order WHERE return_id=?', (return_id,)).fetchone():
        raise ServiceError(409, 'return_order_conflict', 'Return-review order number is already used')
    sequence = next_sequence(db)
    db.execute('''INSERT INTO return_review_order(return_id,order_id,tray_id,case_id,action,reason,examiner,sequence)
                   VALUES(?,?,?,?,?,?,?,?)''',
               (return_id, order_row['order_id'], order_row['tray_id'],
                case_id if case_id is not None else order_row['case_id'],
                order_row['action'], reason, examiner, sequence))
    db.execute("UPDATE retrieval_order SET status='recalled' WHERE order_id=?", (order_row['order_id'],))
    return db.execute('SELECT * FROM return_review_order WHERE return_id=?', (return_id,)).fetchone(), True


# ---------------------------------------------------------------------------
# Retrieval orders (调阅单)
# ---------------------------------------------------------------------------

def register_tray(db, data):
    tray_id = intake.identifier(pick(data, 'tray_id', 'tray', 'sample_tray'), 'tray_id')
    note_value = pick(data, 'note', 'tray_note')
    note = intake.text(note_value, 'tray note', 200) if note_value else ''
    former = db.execute('SELECT tray_id,note FROM sample_tray WHERE tray_id=?', (tray_id,)).fetchone()
    db.execute('INSERT OR IGNORE INTO sample_tray(tray_id,note) VALUES(?,?)', (tray_id, note))
    return {'tray_id': tray_id, 'note': note, 'created': former is None}


def checkout(db, data):
    order_id = intake.identifier(pick(data, 'order_id', 'slip_id', 'retrieval_id', 'order'), 'order_id')
    tray_id = intake.identifier(pick(data, 'tray_id', 'tray', 'sample_tray', 'tray_no'), 'tray_id')
    scope = intake.identifier(pick(data, 'scope'), 'scope')
    term = semantics.lexeme(pick(data, 'term'))
    phase_value = pick(data, 'phase')
    phase = semantics.phase(phase_value) if phase_value is not None else None
    atmosphere_value = pick(data, 'atmosphere')
    if atmosphere_value is not None and atmosphere_value not in semantics.GASES[:-1]:
        raise ValueError('supply a specific observed atmosphere (oxidation or reduction)')
    temperature_label = pick(data, 'temperature', 'temp', 'temperature_label')
    if temperature_label is None:
        raise ValueError('temperature is required when a tray is retrieved')
    unit = pick(data, 'unit', 'temperature_unit', default='C') or 'C'
    qdata = {'scope': scope, 'term': term, 'temperature': str(temperature_label), 'unit': unit}
    if phase is not None:
        qdata['phase'] = phase
    if atmosphere_value is not None:
        qdata['atmosphere'] = atmosphere_value
    prepared = semantics.query(qdata)

    case_id = _optional_identifier(pick(data, 'case', 'case_id', 'repair_case'), 'case')
    generation = projection.head(db)
    if generation == 0:
        raise ServiceError(409, 'no_publication', 'No source generation has been published')
    rows = projection.view(db, generation, scope)
    response = semantics.search(rows, prepared)
    candidate_pairs = sorted({(match['meaning'], match['action']) for match in response['matches']})
    candidate_actions = {pair[1] for pair in candidate_pairs}

    accepted = pick(data, 'action', 'review_action', 'accepted_action')
    if accepted is not None:
        recorded_action = intake.identifier(accepted, 'action')
        if candidate_actions and recorded_action not in candidate_actions:
            raise ValueError('accepted action is not prescribed by the source cards at this temperature')
    elif len(candidate_pairs) == 1:
        recorded_action = candidate_pairs[0][1]
    else:
        recorded_action = None
    recorded_meaning = _optional_identifier(pick(data, 'meaning', 'canonical_defect'), 'meaning')
    if recorded_meaning is None and len(candidate_pairs) == 1:
        recorded_meaning = candidate_pairs[0][0]

    query_digest = encode(qdata)
    former = _fetch_order(db, order_id)
    if former is not None:
        if former['tray_id'] != tray_id or former['query'] != query_digest:
            raise ServiceError(409, 'retrieval_order_conflict',
                               'This retrieval order number already records another tray inquiry')
        existing = _order_to_dict(former, _return_for_order(db, order_id))
        existing['created'] = False
        existing['action_recorded'] = existing['action'] is not None
        return existing

    tray_note_value = pick(data, 'tray_note', 'tray_note_text')
    tray_note = intake.text(tray_note_value, 'tray note', 200) if tray_note_value else ''
    db.execute('INSERT OR IGNORE INTO sample_tray(tray_id,note) VALUES(?,?)', (tray_id, tray_note))
    sequence = next_sequence(db)
    db.execute('''INSERT INTO retrieval_order(
        order_id,tray_id,case_id,scope,term,phase,atmosphere,temperature_label,unit,
        temperature_c,generation,outcome,action,meaning,candidates,query,status,sequence)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'held', ?)''',
               (order_id, tray_id, case_id, scope, term, phase, atmosphere_value,
                str(temperature_label), unit, str(prepared['temp']), generation,
                response['outcome'], recorded_action, recorded_meaning,
                encode([{'id': match['id'], 'meaning': match['meaning'], 'action': match['action'],
                         'reference': match.get('reference')} for match in response['matches']]),
                query_digest, sequence))
    row = _fetch_order(db, order_id)
    result = _order_to_dict(row)
    result['created'] = True
    result['action_recorded'] = recorded_action is not None
    return result


def read_order(db, data):
    order_id = intake.identifier(pick(data, 'order_id', 'slip_id', 'retrieval_id', 'order'), 'order_id')
    row = _fetch_order(db, order_id)
    if row is None:
        raise ServiceError(404, 'retrieval_order_missing', 'Retrieval order was not found')
    result = _order_to_dict(row, _return_for_order(db, order_id))
    result['created'] = None
    return result


def list_orders(db, data):
    scope = pick(data, 'scope')
    case_id = _optional_identifier(pick(data, 'case', 'case_id'), 'case')
    tray_id = _optional_identifier(pick(data, 'tray_id', 'tray'), 'tray_id')
    after = intake.integer(pick(data, 'after', 'after_sequence', default=0), 'after', 0)
    limit = intake.integer(pick(data, 'limit', default=20), 'limit', 1, 100)
    sql = 'SELECT * FROM retrieval_order WHERE sequence>? '
    params = [after]
    if scope is not None:
        sql += 'AND scope=? '
        params.append(intake.identifier(scope, 'scope'))
    if case_id is not None:
        sql += 'AND (case_id IS NULL OR case_id=?) '
        params.append(case_id)
    if tray_id is not None:
        sql += 'AND tray_id=? '
        params.append(tray_id)
    sql += 'ORDER BY sequence LIMIT ?'
    params.append(limit + 1)
    rows = db.execute(sql, params).fetchall()
    selected = rows[:limit]
    orders = [_order_to_dict(row, _return_for_order(db, row['order_id'])) for row in selected]
    return {'orders': orders, 'next_after': selected[-1]['sequence'] if len(rows) > limit else None,
            'count': len(orders)}


def mark_returned(db, data):
    order_id = pick(data, 'order_id', 'slip_id', 'retrieval_id', 'order')
    tray_id = pick(data, 'tray_id', 'tray', 'sample_tray')
    if order_id is None and tray_id is not None:
        row = db.execute('SELECT * FROM retrieval_order WHERE tray_id=? ORDER BY sequence DESC LIMIT 1',
                         (intake.identifier(tray_id, 'tray_id'),)).fetchone()
        if row is None:
            raise ServiceError(404, 'retrieval_order_missing', 'No retrieval order for this tray')
    else:
        order_id = intake.identifier(order_id, 'order_id')
        row = _fetch_order(db, order_id)
        if row is None:
            raise ServiceError(404, 'retrieval_order_missing', 'Retrieval order was not found')
    db.execute("UPDATE retrieval_order SET status='returned' WHERE order_id=?", (row['order_id'],))
    updated = _fetch_order(db, row['order_id'])
    result = _order_to_dict(updated, _return_for_order(db, updated['order_id']))
    result['returned'] = True
    return result


def create_return(db, data):
    return_id = pick(data, 'return_id', 'review_order_id', 'return_order_id', 'check_id')
    order_id = pick(data, 'order_id', 'slip_id', 'retrieval_id', 'order')
    tray_id = pick(data, 'tray_id', 'tray', 'sample_tray')
    if order_id is None and tray_id is not None:
        row = db.execute('SELECT * FROM retrieval_order WHERE tray_id=? ORDER BY sequence DESC LIMIT 1',
                         (intake.identifier(tray_id, 'tray_id'),)).fetchone()
        if row is None:
            raise ServiceError(404, 'retrieval_order_missing', 'No retrieval order for this tray')
        order_row = row
    else:
        if order_id is None:
            raise ValueError('order_id or tray_id is required to open a return-review order')
        order_row = _fetch_order(db, intake.identifier(order_id, 'order_id'))
        if order_row is None:
            raise ServiceError(404, 'retrieval_order_missing', 'Retrieval order was not found')
    reason_value = pick(data, 'reason', 'note')
    reason = intake.text(reason_value if reason_value is not None else 'lost accepted action requires return review',
                         'reason', 300)
    examiner = _optional_identifier(pick(data, 'examiner', 'owner', 'operator'), 'examiner')
    case_id = _optional_identifier(pick(data, 'case', 'case_id'), 'case')
    record, created = _insert_return(db, order_row, reason, return_id=return_id,
                                      examiner=examiner, case_id=case_id)
    return {
        'return_id': record['return_id'], 'return_order_id': record['return_id'],
        'order_id': record['order_id'], 'slip_id': record['order_id'],
        'tray_id': record['tray_id'], 'case_id': record['case_id'],
        'action': record['action'], 'reason': record['reason'], 'examiner': record['examiner'],
        'sequence': record['sequence'], 'created_at': record['created_at'],
        'created': created,
    }


def list_returns(db, data):
    scope = pick(data, 'scope')
    limit = intake.integer(pick(data, 'limit', default=100), 'limit', 1, 200)
    if scope is not None:
        rows = db.execute('''SELECT r.* FROM return_review_order r
                             JOIN retrieval_order o ON o.order_id=r.order_id
                             WHERE o.scope=? ORDER BY r.sequence DESC LIMIT ?''',
                          (intake.identifier(scope, 'scope'), limit)).fetchall()
    else:
        rows = db.execute('SELECT * FROM return_review_order ORDER BY sequence DESC LIMIT ?',
                          (limit,)).fetchall()
    return {'return_orders': [dict(row) for row in rows], 'count': len(rows)}


# ---------------------------------------------------------------------------
# Card planning and repair-case closure readback
# ---------------------------------------------------------------------------

def _vocabulary_entries(cards, labels):
    return [dict(row) for label in labels for row in cards[label]]


def _plan_payload(db, data, fence_sequence=None):
    case_id = _optional_identifier(pick(data, 'case', 'case_id'), 'case')
    scope = _resolve_scope(db, data, case_id)
    if data.get('generation') is not None:
        generation = projection.generation(db, data.get('generation'))
    else:
        generation = projection.head(db)
    if generation == 0:
        raise ServiceError(409, 'no_publication', 'No source generation has been published')
    rows = projection.view(db, generation, scope)
    cards = cards_mod.group_cards(rows)
    orders = _load_orders(db, scope, case_id=case_id, before_sequence=fence_sequence)

    explicit = pick(data, 'cards', 'card_selection', 'selected_cards')
    groups = pick(data, 'card_groups', 'candidate_groups', 'groups')

    if explicit is not None:
        if not isinstance(explicit, list) or not all(isinstance(item, str) for item in explicit):
            raise ValueError('cards must be a list of source-card reference labels')
        unknown = [label for label in explicit if label not in cards]
        if unknown:
            raise ServiceError(422, 'unknown_source_card',
                               f'Card not present in the published manual: {unknown[0]}')
        chosen = cards_mod.evaluate_labels(explicit, cards, orders)
        if not chosen['feasible']:
            raise ServiceError(409, 'card_selection_conflict',
                               'The selected whole cards still prescribe conflicting defects or actions',
                               details={'conflicts': chosen['conflicts']})
        ranked, policy, meta = [chosen], 'explicit_card_selection', {
            'enumerated': 1, 'feasible_count': 1,
            'selection_rule': 'operator_supplied_cards', 'frontier': []}
    else:
        chosen, ranked, policy, meta = cards_mod.optimize(cards, orders, candidate_groups=groups)
        if chosen is None:
            raise ServiceError(409, 'no_feasible_card_set',
                               'No whole-card combination is conflict-free; publish corrected cards first',
                               details={'candidates': [
                                   {'cards': metric['cards'], 'feasible': metric['feasible'],
                                    'conflict_count': len(metric['conflicts'])} for metric in ranked]})

    missing = [entry for entry in chosen['trays']
               if not entry['applies'] and not entry['has_return_order']]
    usual_returns = [entry for entry in chosen['trays'] if entry['applies']]
    coverage_summary = [
        {'context': key, 'term': item['term'], 'phase': item['phase'],
         'atmosphere': item['atmosphere'], 'width_c': item['width_c'],
         'width_exact': item['width_exact'], 'segments_c': item['segments_c']}
        for key, item in sorted(chosen['coverage'].items())
    ]
    return {
        'case': case_id, 'scope': scope, 'generation': generation,
        'cards_available': sorted(cards.keys()), 'card_count_available': len(cards),
        'selected_cards': chosen['cards'], 'cards_selected': chosen['cards'],
        'card_count': chosen['card_count'],
        'selection_policy': policy, 'selection_rule': meta.get('selection_rule'),
        'optimization': {key: meta.get(key) for key in ('enumerated', 'feasible_count', 'frontier', 'selection_rule')},
        'candidates': [_candidate_summary(metric) for metric in ranked],
        'coverage': chosen['coverage'],
        'coverage_summary': coverage_summary,
        'coverage_by_context': chosen['coverage_by_context'],
        'coverage_widths': chosen['coverage_by_context'],
        'coverage_celsius': chosen['coverage_by_context'],
        'coverage_widths_celsius': chosen['coverage_by_context'],
        'coverage_total_celsius': chosen['coverage_total_c'],
        'covered_contexts': list(chosen['coverage'].keys()),
        'vocabulary': _vocabulary_entries(cards, chosen['cards']),
        'field_vocabulary': _vocabulary_entries(cards, chosen['cards']),
        'entries': _vocabulary_entries(cards, chosen['cards']),
        'trays': chosen['trays'],
        'usual_return_trays': usual_returns,
        'return_as_usual': [entry['order_id'] for entry in usual_returns],
        'recalled_trays': chosen['recalled_tray_ids'],
        'recalled_sample_trays': chosen['recalled_tray_ids'],
        'trays_to_recall': chosen['recalled'],
        'trays_to_return': chosen['recalled'],
        'recalled_orders': chosen['recalled_order_ids'],
        'recall_orders': chosen['recalled_order_ids'],
        'recall_count': chosen['recall_count'],
        'missing_return_orders': missing,
        'closure_ready': len(missing) == 0,
        'order_count': len(orders),
    }


def _candidate_summary(metric):
    return {
        'cards': metric['cards'], 'card_count': metric['card_count'],
        'feasible': metric['feasible'],
        'coverage_by_context': metric['coverage_by_context'],
        'coverage_total_celsius': metric['coverage_total_c'],
        'recall_count': metric['recall_count'],
        'recalled_trays': metric['recalled_tray_ids'],
        'conflict_count': len(metric['conflicts']),
    }


def plan(db, data):
    return _plan_payload(db, data)


def compile_vocabulary(db, data):
    payload = _plan_payload(db, data)
    return {
        'scope': payload['scope'], 'generation': payload['generation'],
        'cards': payload['selected_cards'], 'card_count': payload['card_count'],
        'status': 'field_ready' if payload['closure_ready'] or data.get('cards') is not None else 'planned',
        'coverage': payload['coverage'], 'coverage_by_context': payload['coverage_by_context'],
        'coverage_celsius': payload['coverage_celsius'],
        'entries': payload['vocabulary'], 'vocabulary': payload['vocabulary'],
        'note': 'Each temperature point has at most one defect and review action in this card set',
    }


def settle(db, data):
    """Persist the closure readback for a repair case; enforce return-order gate."""
    case_id = intake.identifier(pick(data, 'case', 'case_id'), 'case')
    case = db.execute('SELECT * FROM repair_case WHERE case_id=?', (case_id,)).fetchone()
    if case is None:
        raise ServiceError(404, 'case_missing', 'Repair case was not found')
    existing = db.execute('SELECT readback FROM repair_closure WHERE case_id=?', (case_id,)).fetchone()
    if existing is not None:
        return json.loads(existing['readback'])

    # The fence marker is allocated inside the closure write transaction; every
    # checkout committed before this transaction holds the lock has a smaller
    # sequence and is included.
    fence = next_sequence(db)
    payload = _plan_payload(db, data, fence_sequence=fence)

    missing = payload['missing_return_orders']
    issued = []
    if missing and data.get('issue_missing_returns') is True:
        for entry in missing:
            order_row = _fetch_order(db, entry['order_id'])
            record, created = _insert_return(
                db, order_row,
                intake.text(pick(data, 'return_reason') or
                            f"Action {entry['recorded_action']} no longer prescribed after card selection",
                            'return_reason', 300),
                examiner=_optional_identifier(pick(data, 'examiner', 'owner'), 'examiner'),
                case_id=case_id)
            issued.append({'return_id': record['return_id'], 'order_id': record['order_id'],
                           'tray_id': record['tray_id'], 'created': created})
        payload = _plan_payload(db, data, fence_sequence=fence)
        missing = payload['missing_return_orders']

    if missing:
        raise ServiceError(409, 'return_review_required',
                           f'{len(missing)} retrieved tray(s) lost their recorded action; '
                           'create a return-review order for each before closing the case',
                           details={'missing_return_orders': missing,
                                    'recalled_trays': payload['recalled_trays'],
                                    'action': 'create-return-review-order'})

    return_orders = []
    for entry in payload['trays']:
        if entry['has_return_order']:
            record = _return_for_order(db, entry['order_id'])
            if record is not None:
                return_orders.append(dict(record))
    payload['return_orders'] = return_orders
    payload['issued_return_orders'] = issued
    payload['fence_sequence'] = fence

    db.execute('''INSERT INTO repair_closure(
        case_id,scope,generation,fence_sequence,selected_cards,plan,readback)
        VALUES(?,?,?,?,?,?,?)''',
               (case_id, payload['scope'], payload['generation'], fence,
                encode(payload['selected_cards']),
                encode({'policy': payload['selection_policy'], 'optimization': payload['optimization'],
                        'candidates': payload['candidates']}),
                encode(payload)))
    return payload


def read_closure(db, data):
    case_id = intake.identifier(pick(data, 'case', 'case_id'), 'case')
    row = db.execute('SELECT * FROM repair_closure WHERE case_id=?', (case_id,)).fetchone()
    if row is None:
        case = db.execute('SELECT case_id,report_id,closed_report,resolution FROM repair_case WHERE case_id=?',
                          (case_id,)).fetchone()
        if case is None:
            raise ServiceError(404, 'case_missing', 'Repair case was not found')
        return {'case': case_id, 'closed': case['closed_report'] is not None,
                'closure': None, 'note': 'Case has no card-selection closure readback yet'}
    readback = json.loads(row['readback'])
    return {'case': case_id, 'closure': readback, **readback}

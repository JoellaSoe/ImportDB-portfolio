"""Save issue activity and its visible timeline in a single transaction."""

EDIT_FIELDS = ('issue_type', 'status', 'priority', 'next_action', 'next_action_by',
               'amazon_case_id', 'description', 'worth_solving', 'unsolvable_reason')
FIELD_LABELS = dict(issue_type='Type', status='Status', priority='Prioriteit',
                    next_action='Volgende actie', next_action_by='Volgende actie door',
                    amazon_case_id='Amazon case ID', description='Omschrijving',
                    worth_solving='Waardevol om op te lossen', unsolvable_reason='Reden niet oplosbaar')
# These fields are already recorded by trg_issues_after_update.
TRIGGER_FIELDS = {'status', 'priority', 'next_action_by', 'worth_solving'}


def _normal(field, value):
    if value in (None, ''):
        return None
    return int(value) if field in {'priority', 'worth_solving', 'next_action_by'} else str(value)


def save_issue_activity(conn, issue_id, user_id, *, comment=None, values=None, value_labels=None):
    """Return whether activity was saved; roll back all writes on any failure."""
    previous_autocommit = conn.autocommit
    cur = None
    try:
        conn.autocommit = False
        cur = conn.cursor(dictionary=True)
        cur.execute('SELECT * FROM issues WHERE issue_id = %s FOR UPDATE', (issue_id,))
        before = cur.fetchone()
        if not before:
            raise LookupError('Issue not found')
        if values is not None:
            assert set(values) == set(EDIT_FIELDS)
            if all(_normal(f, before.get(f)) == _normal(f, values[f]) for f in EDIT_FIELDS):
                conn.rollback()
                return False
            cur.execute('UPDATE issues SET ' + ', '.join(f'{f} = %s' for f in EDIT_FIELDS) +
                        ', updated_at = NOW() WHERE issue_id = %s',
                        tuple(values[f] for f in EDIT_FIELDS) + (issue_id,))
            # Compare the persisted values, including any database trigger changes.
            cur.execute('SELECT * FROM issues WHERE issue_id = %s', (issue_id,))
            after = cur.fetchone()
            changed = [f for f in EDIT_FIELDS if _normal(f, before.get(f)) != _normal(f, after.get(f))]
            labels = value_labels or {}
            owner_ids = {_normal('next_action_by', row.get('next_action_by')) for row in (before, after)} - {None}
            if owner_ids:
                cur.execute('SELECT id, username FROM users WHERE id IN (' + ','.join(['%s'] * len(owner_ids)) + ')', tuple(sorted(owner_ids)))
                labels = dict(labels, next_action_by={row['id']: row['username'] for row in cur.fetchall()})
            def display(field, value):
                value = _normal(field, value)
                return str(labels.get(field, {}).get(value, value)) if value is not None else '(leeg)'
            comment = 'Issue gewijzigd:\n' + '\n'.join(
                f'{FIELD_LABELS[f]}: {display(f, before.get(f))} → {display(f, after.get(f))}' for f in changed)
            for field in changed:
                if field not in TRIGGER_FIELDS:
                    cur.execute('INSERT INTO issue_history (issue_id, changed_by, field_name, old_value, new_value, created_at) VALUES (%s, %s, %s, %s, %s, NOW())',
                                (issue_id, user_id, field, before.get(field), after.get(field)))
        else:
            comment = (comment or '').strip()
            if not comment:
                conn.rollback()
                return False
            cur.execute('UPDATE issues SET updated_at = NOW() WHERE issue_id = %s', (issue_id,))
        cur.execute('INSERT INTO issue_comments (issue_id, user_id, comment_text, comment_type, created_at) VALUES (%s, %s, %s, %s, NOW())',
                    (issue_id, user_id, comment, 'internal_note' if values is not None else 'comment'))
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        if cur is not None:
            cur.close()
        conn.autocommit = previous_autocommit

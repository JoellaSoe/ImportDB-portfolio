from unittest.mock import Mock

import pytest

from issue_activity import EDIT_FIELDS, save_issue_activity


def connection(before=None, after=None):
    conn = Mock(autocommit=True)
    cur = conn.cursor.return_value
    cur.fetchone.side_effect = [before or dict(issue_id=1), after]
    cur.fetchall.return_value = []
    return conn, cur


def test_comment_updates_parent_and_uses_numeric_author_in_one_transaction():
    conn, cur = connection()
    assert save_issue_activity(conn, 1, 7, comment='  An update  ')
    statements = cur.execute.call_args_list
    assert 'FOR UPDATE' in statements[0].args[0]
    assert 'updated_at = NOW()' in statements[1].args[0]
    assert statements[2].args[1] == (1, 7, 'An update', 'comment')
    conn.commit.assert_called_once()
    conn.rollback.assert_not_called()
    assert conn.autocommit is True


def test_comment_failure_rolls_back_parent_timestamp():
    conn, cur = connection()
    cur.execute.side_effect = [None, None, RuntimeError('insert failed')]
    with pytest.raises(RuntimeError, match='insert failed'):
        save_issue_activity(conn, 1, 7, comment='Update')
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    cur.close.assert_called_once()
    assert conn.autocommit is True


def test_missing_issue_does_not_create_orphan_activity():
    conn, cur = connection()
    cur.fetchone.side_effect = [None]
    with pytest.raises(LookupError):
        save_issue_activity(conn, 1, 7, comment='Update')
    assert cur.execute.call_count == 1
    conn.commit.assert_not_called()


def test_edit_records_old_new_values_without_generic_or_duplicate_history():
    before = dict.fromkeys(EDIT_FIELDS)
    before.update(issue_type='listing', status='new', priority=3, worth_solving=1, description='Before')
    after = dict(before, status='in_progress', description='After', amazon_case_id='CASE123')
    conn, cur = connection(before, after)
    assert save_issue_activity(conn, 1, 7, values=after, value_labels={'status': {'new': 'Nieuw', 'in_progress': 'In behandeling'}})
    history = [call.args[1] for call in cur.execute.call_args_list if 'INSERT INTO issue_history' in call.args[0]]
    assert {row[2] for row in history} == {'description', 'amazon_case_id'}
    comment = cur.execute.call_args_list[-1].args[1]
    assert comment[:2] == (1, 7)
    assert 'Status: Nieuw → In behandeling' in comment[2]
    assert 'Omschrijving: Before → After' in comment[2]
    assert 'Amazon case ID: (leeg) → CASE123' in comment[2]
    assert 'Prioriteit:' not in comment[2]
    assert comment[3] == 'internal_note'


def test_unchanged_form_does_not_touch_timestamp_or_add_timeline_entry():
    before = dict.fromkeys(EDIT_FIELDS)
    before.update(issue_type='listing', status='new', priority=3, worth_solving=1, next_action_by=7)
    values = dict(before, priority='3', worth_solving='1', next_action='', next_action_by='7')
    conn, cur = connection(before)
    assert save_issue_activity(conn, 1, 7, values=values) is False
    assert cur.execute.call_count == 1
    conn.commit.assert_not_called()


def test_history_failure_rolls_back_case_edit_and_timeline():
    before = dict.fromkeys(EDIT_FIELDS)
    before.update(description='Before')
    after = dict(before, description='After')
    conn, cur = connection(before, after)
    cur.execute.side_effect = [None, None, None, RuntimeError('history failed')]
    with pytest.raises(RuntimeError, match='history failed'):
        save_issue_activity(conn, 1, 7, values=after)
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()

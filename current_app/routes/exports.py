"""CSV export controls, presets, job status, and downloads."""

import json
import logging
import os
import threading
import uuid

from flask import current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from pymysql.converters import escape_string

from csv_exports import (
    get_export_file_path, get_status_path, list_csv_export_history, read_export_status,
    run_multiple_csv_export_job, write_export_status,
)
from db import execute_query, fetch_all, fetch_one
from forms import MultiTableExportForm


@login_required
def get_all_tables():
    try:
        # Fetch all table names from the current database
        query = "SHOW TABLES"
        tables = fetch_all(query)
        table_list = [list(table.values())[0] for table in tables if list(table.values())[0] != "active_products"]  # Extract table names

        return jsonify({'success': True, 'tables': table_list}), 200
    except Exception as e:
        logging.error(f"Error fetching tables: {e}")
        return jsonify({'success': False, 'message': 'Error fetching tables.'}), 500


@login_required
def get_columns_multiple():
    selected_tables = request.args.getlist('tables')
    if not selected_tables:
        return jsonify({'success': False, 'message': 'No tables selected.'}), 400
    try:
        columns_data = {}
        for table in selected_tables:
            query = "SHOW COLUMNS FROM `{}`".format(escape_string(table))
            columns = fetch_all(query)
            if columns is not None:
                columns_data[table] = [col['Field'] for col in columns]
            else:
                columns_data[table] = []
        return jsonify({'success': True, 'columns': columns_data}), 200
    except Exception as e:
        logging.error(f"Error fetching columns for multiple tables: {e}")
        return jsonify({'success': False, 'message': 'Error fetching columns.'}), 500


@login_required
def save_preset():
    try:
        data = request.get_json() or {}

        preset_name = (data.get('presetName') or '').strip()
        tables = data.get('tables') or []
        columns = data.get('columns') or []
        user_id = current_user.id

        if not preset_name or not tables or not columns:
            return jsonify({
                'success': False,
                'message': 'Missing preset name, tables or columns.'
            }), 400

        tables_json = json.dumps(tables)
        columns_json = json.dumps(columns)

        existing = fetch_one(
            """
            SELECT id
            FROM export_presets
            WHERE user_id = %s
              AND preset_name = %s
            LIMIT 1
            """,
            params=(user_id, preset_name)
        )

        if existing:
            query = """
                UPDATE export_presets
                SET tables = %s,
                    columns = %s
                WHERE id = %s
                  AND user_id = %s
            """

            success = execute_query(
                query,
                params=(tables_json, columns_json, existing['id'], user_id)
            )

            if success:
                return jsonify({
                    'success': True,
                    'message': f'Preset "{preset_name}" updated successfully.'
                }), 200

            return jsonify({
                'success': False,
                'message': 'Error updating preset.'
            }), 500

        query = """
            INSERT INTO export_presets
                (user_id, preset_name, tables, columns, created_at)
            VALUES
                (%s, %s, %s, %s, NOW())
        """

        success = execute_query(
            query,
            params=(user_id, preset_name, tables_json, columns_json)
        )

        if success:
            return jsonify({
                'success': True,
                'message': f'Preset "{preset_name}" saved successfully.'
            }), 200

        return jsonify({
            'success': False,
            'message': 'Error saving preset.'
        }), 500

    except Exception as e:
        logging.error(f"Error saving preset: {e}")
        return jsonify({
            'success': False,
            'message': 'An unexpected error occurred.'
        }), 500


@login_required
def delete_preset():
    logging.debug("Delete preset pressed")
    preset_id = request.form.get('id')
    query = """
        DELETE FROM export_presets WHERE id = %s
    """
    params = (preset_id,)

    execution = execute_query(query, params)

    logging.info(f'Deleted preset: {preset_id}, response: {execution}')

    return(str(execution))


@login_required
def get_presets():
    try:
        user_id = current_user.id
        query = "SELECT id, preset_name, tables, columns FROM export_presets WHERE user_id = %s"
        presets = fetch_all(query, params=(user_id,))
        if presets is None:
            presets = []
        # Parse the JSON stored in the database.
        for preset in presets:
            preset['tables'] = json.loads(preset['tables'])
            preset['columns'] = json.loads(preset['columns'])
        return jsonify({'success': True, 'presets': presets}), 200
    except Exception as e:
        logging.error(f"Error fetching presets: {e}")
        return jsonify({'success': False, 'message': 'Error fetching presets.'}), 500


def start_csv_export_multiple():

    try:
        selected_tables = request.form.getlist('tables')
        selected_columns = request.form.getlist('columns')
        preset_name = request.form.get('preset_name', '').strip()

        if not selected_tables:
            return jsonify({
                "success": False,
                "message": "Please select at least one table."
            }), 400

        if not selected_columns:
            return jsonify({
                "success": False,
                "message": "Please select at least one column."
            }), 400

        job_id = uuid.uuid4().hex

        write_export_status(job_id, {
            "status": "queued",
            "message": "Export has been queued...",
            "filename": None,
            "download_ready": False,
            "rows_exported": 0
        })

        app = current_app._get_current_object()

        thread = threading.Thread(
            target=run_multiple_csv_export_job,
            args=(app, job_id, selected_tables, selected_columns, preset_name),
            daemon=True
        )
        thread.start()

        return jsonify({
            "success": True,
            "job_id": job_id,
            "message": "Export started."
        })

    except Exception as e:
        logging.error(f"Error starting CSV export: {e}")

        return jsonify({
            "success": False,
            "message": str(e)
        }), 500


def csv_export_multiple_status(job_id):
    status = read_export_status(job_id)

    if not status:
        return jsonify({
            "success": False,
            "message": "Export job not found."
        }), 404

    return jsonify({
        "success": True,
        "job_id": job_id,
        **status
    })


def download_csv_export_multiple(job_id):
    status = read_export_status(job_id)

    if not status:
        flash("Export job not found.", "danger")
        return redirect(url_for("export_csv_multiple"))

    if status.get("status") != "finished" or not status.get("download_ready"):
        flash("Export is not ready yet.", "warning")
        return redirect(url_for("export_csv_multiple"))

    filename = status.get("filename")

    if not filename:
        flash("Export file is missing.", "danger")
        return redirect(url_for("export_csv_multiple"))

    file_path = get_export_file_path(filename)

    if not os.path.exists(file_path):
        flash("Export file no longer exists.", "danger")
        logging.error(f"CSV export file missing: {file_path}")
        return redirect(url_for("export_csv_multiple"))

    return send_file(
        file_path,
        mimetype="text/csv",
        as_attachment=True,
        download_name=filename
    )


def export_csv_multiple():
    form = MultiTableExportForm()

    try:
        query = "SHOW TABLES"
        tables = fetch_all(query)
        table_list = [list(table.values())[0] for table in tables if list(table.values())[0] != "active_products"]
        form.tables.choices = [(table, table) for table in table_list]
    except Exception as e:
        logging.error(f"Error fetching tables: {e}")
        flash('Error fetching tables from the database.', 'danger')
        form.tables.choices = []

    export_history = list_csv_export_history()

    return render_template(
        'export_csv_multiple.html',
        form=form,
        export_history=export_history
    )


def delete_csv_export_multiple(job_id):
    try:
        status = read_export_status(job_id)

        if not status:
            return jsonify({
                "success": False,
                "message": "Export job not found."
            }), 404

        filename = status.get("filename")

        if filename:
            file_path = get_export_file_path(filename)

            if os.path.exists(file_path):
                os.remove(file_path)

        status_path = get_status_path(job_id)

        if os.path.exists(status_path):
            os.remove(status_path)

        return jsonify({
            "success": True,
            "message": "Export deleted."
        })

    except Exception as e:
        logging.error(f"Error deleting CSV export {job_id}: {e}")

        return jsonify({
            "success": False,
            "message": str(e)
        }), 500
